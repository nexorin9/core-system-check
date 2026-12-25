"""文件投递取数：读 ``inbox/{ward_code}/{period}/`` 下的 xlsx / csv。

院内最常见的交材料方式就是丢文件，而各科室模板都不一样：多表头、合并单元格残留空列、
GB18030 生僻字、空值脏行、缺列都可能。两条纪律贯穿本模块：

1. **坏行逐行报错定位到行号，绝不静默丢弃** —— 该行不参与判定，但进错误清单并计入
   批次摘要「解析失败 N 行」。语义等价于源码侧「解析失败带文本范围位置」的机制：
   错误对象里同时带着**错误类型**与**位置**，而不是一个笼统的「读取失败」。
2. **缺列不填默认值** —— 缺「级别」列时，相关条款判不可判定，而不是猜一个最低级别。
"""

from __future__ import annotations

import csv
import datetime as dt
import pathlib
from dataclasses import dataclass, field
from typing import Optional, Sequence

from charset_normalizer import from_bytes

from core_system_check.adapters.base import (
    KIND_DUTY_SLOTS,
    KIND_OPERATIONS,
    KIND_RECORDS,
    DutySlot,
    ExecutionRecord,
    FetchResult,
    ParseResult,
    RowError,
)
from core_system_check.errors import IngestError

# ---------------------------------------------------------------------------
# 列名映射：院内模板列名各科室不一样，用别名表把不同写法归一到内部字段。
# ---------------------------------------------------------------------------

RECORD_COLUMN_ALIASES: dict[str, str] = {
    "病区编码": "ward_code",
    "病区": "ward_code",
    "ward_code": "ward_code",
    "记录编号": "record_id",
    "记录id": "record_id",
    "record_id": "record_id",
    "住院号": "inpatient_no",
    "inpatient_no": "inpatient_no",
    "记录类型": "record_type",
    "type": "record_type",
    "发生时间": "occurred_at",
    "记录时间": "occurred_at",
    "occurred_at": "occurred_at",
    "医师工号": "staff_id",
    "工号": "staff_id",
    "staff_id": "staff_id",
    "医师姓名": "staff_name",
    "姓名": "staff_name",
    "staff_name": "staff_name",
    "医师职称": "staff_title",
    "职称": "staff_title",
    "staff_title": "staff_title",
    "记录正文": "text",
    "正文": "text",
    "text": "text",
}

ROSTER_COLUMN_ALIASES: dict[str, str] = {
    "病区编码": "ward_code",
    "病区": "ward_code",
    "日期": "day",
    "排班日期": "day",
    "工号": "staff_id",
    "医师工号": "staff_id",
    "staff_id": "staff_id",
    "姓名": "staff_name",
    "医师姓名": "staff_name",
    "staff_name": "staff_name",
    "职称": "staff_title",
    "级别": "staff_level",
    "查房级别": "staff_level",
    "staff_level": "staff_level",
    "是否工作日": "is_workday",
    "is_workday": "is_workday",
    "班次": "shift",
    "shift": "shift",
}

RECORD_REQUIRED = ("record_id", "ward_code", "occurred_at")
ROSTER_REQUIRED = ("staff_id", "day", "is_workday")

#: 合并单元格残留会让续行的病区编码 / 记录类型留空 —— 这些列沿用上一行的取值。
FILL_DOWN_COLUMNS = ("ward_code", "record_type")

#: 正文里的计划性表述：这类记录**尚未发生**，是否构成一次真实执行交由语义通道判定。
PLAN_MARKERS = (
    "尚未执行",
    "待执行",
    "查房计划",
    "拟明日",
    "拟于",
    "待查房",
    "择日",
    "已排班",
)

_TIME_FORMATS = (
    ("%Y-%m-%d %H:%M:%S", True),
    ("%Y-%m-%d %H:%M", True),
    ("%Y-%m-%d %H", False),
    ("%Y-%m-%d", False),
    ("%Y/%m/%d %H:%M:%S", True),
    ("%Y/%m/%d %H:%M", True),
    ("%Y/%m/%d %H", False),
)


def _normalize(cell: object) -> str:
    return str(cell if cell is not None else "").strip()


def _detect_encoding(raw: bytes) -> str:
    """嗅探编码：先用编码探测器，失败再退回 UTF-8 / GB18030 试解。"""
    match = from_bytes(raw).best()
    if match is not None and match.encoding:
        name = match.encoding.lower().replace("_", "-")
        if name in {"utf-8", "gb18030", "gbk", "gb2312", "big5"}:
            return name
    for candidate in ("utf-8", "gb18030"):
        try:
            raw.decode(candidate)
        except UnicodeDecodeError:
            continue
        return candidate
    raise IngestError("E_ENCODING", f"文件既不是 UTF-8 也不是 GB18030（{len(raw)} 字节）")


def _decode(raw: bytes) -> tuple[str, str]:
    encoding = _detect_encoding(raw)
    try:
        return raw.decode(encoding), encoding
    except UnicodeDecodeError as exc:
        # 补强：探测器给出的窄编码（gbk / gb2312 / big5）解不开时，
        # 退回 GB18030（超集）再试一次，仍失败才报编码错。
        if encoding != "gb18030":
            try:
                return raw.decode("gb18030"), "gb18030"
            except UnicodeDecodeError:
                pass
        raise IngestError("E_ENCODING", f"按 {encoding} 解码失败：{exc}") from exc


def _canonical_header(cells: Sequence[object], aliases: dict[str, str]) -> dict[str, int]:
    """把一行表头映射成 {内部字段名: 列下标}。"""
    mapping: dict[str, int] = {}
    for index, cell in enumerate(cells):
        key = aliases.get(_normalize(cell))
        if key is not None and key not in mapping:
            mapping[key] = index
    return mapping


def _find_header(
    rows: Sequence[Sequence[object]], aliases: dict[str, str], required: Sequence[str]
) -> tuple[int, dict[str, int]]:
    """在表头区里找出真正的列名行。

    院内导出常带抬头行与导出条件行（多表头），因此不能假设第 1 行就是列名。
    逐行尝试：候选行必须覆盖全部必填列，才认定为表头行。
    """
    for index, cells in enumerate(rows[:12]):
        mapping = _canonical_header(cells, aliases)
        if all(field in mapping for field in required):
            return index, mapping
    raise IngestError("E_NO_HEADER", f"前 12 行内未找到覆盖 {', '.join(required)} 的表头行")


def parse_time(raw: str) -> tuple[dt.datetime, bool]:
    """解析时间戳，返回（时间值, 是否精确到分钟）。"""
    value = _normalize(raw)
    if not value:
        raise ValueError("时间字段为空")
    text = value.replace("T", " ")
    for fmt, minute_precision in _TIME_FORMATS:
        try:
            return dt.datetime.strptime(text, fmt), minute_precision
        except ValueError:
            continue
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"无法解析时间「{value}」") from exc
    return parsed, parsed.minute != 0 or parsed.second != 0


def _parse_bool(raw: str, field_name: str) -> bool:
    value = _normalize(raw)
    if value in {"是", "Y", "y", "true", "True", "1"}:
        return True
    if value in {"否", "N", "n", "false", "False", "0"}:
        return False
    raise ValueError(f"{field_name} 取值「{value}」不是「是 / 否」")


def _row_text(cells: Sequence[object]) -> str:
    return ",".join(_normalize(cell) for cell in cells)


def _plan_marker(text: str) -> str:
    for marker in PLAN_MARKERS:
        if marker in text:
            return marker
    return ""


def _read_csv_rows(path: pathlib.Path) -> tuple[list[list[str]], str, int]:
    raw = path.read_bytes()
    text, encoding = _decode(raw)
    lines = text.splitlines()
    reader = csv.reader(lines)
    rows = [list(row) for row in reader]
    return rows, encoding, len(lines)


def _read_xlsx_rows(path: pathlib.Path) -> tuple[list[list[object]], str, int]:
    from openpyxl import load_workbook

    workbook = load_workbook(filename=path, read_only=True, data_only=True)
    sheet = workbook[workbook.sheetnames[0]]
    rows: list[list[object]] = []
    for row in sheet.iter_rows(values_only=True):
        rows.append(list(row))
    workbook.close()
    return rows, "xlsx", len(rows)


def read_records(path: str | pathlib.Path) -> ParseResult:
    """读一份病区执行记录导出，返回记录 + 错误清单。"""
    file_path = pathlib.Path(path)
    if not file_path.exists():
        raise IngestError("E_FILE_NOT_FOUND", str(file_path))
    if file_path.suffix.lower() == ".xlsx":
        raw_rows, encoding, total = _read_xlsx_rows(file_path)
    else:
        raw_rows, encoding, total = _read_csv_rows(file_path)
    if not raw_rows:
        raise IngestError("E_NO_HEADER", f"{file_path} 为空文件")

    header_index, mapping = _find_header(raw_rows, RECORD_COLUMN_ALIASES, RECORD_REQUIRED)
    width = len(raw_rows[header_index])
    result = ParseResult(source_file=str(file_path), encoding=encoding, total_lines=total)

    previous: dict[str, str] = {}
    seen_record_ids: set[str] = set()
    for offset, cells in enumerate(raw_rows[header_index + 1 :], start=header_index + 2):
        if all(_normalize(cell) == "" for cell in cells):
            continue
        line_no = offset
        values: dict[str, str] = {}
        for field_name, index in mapping.items():
            values[field_name] = _normalize(cells[index]) if index < len(cells) else ""
        # 合并单元格残留：病区编码 / 记录类型沿用上一行
        for field_name in FILL_DOWN_COLUMNS:
            if not values.get(field_name) and previous.get(field_name):
                values[field_name] = previous[field_name]
        previous = {key: values.get(key, "") for key in FILL_DOWN_COLUMNS}

        if len(cells) < width:
            result.errors.append(
                RowError(
                    source_file=str(file_path),
                    line_no=line_no,
                    code="E_PARSE_MISSING_COLUMN",
                    detail=f"字段数少于表头列数（表头 {width} 列，实际 {len(cells)} 列）",
                    raw=_row_text(cells),
                )
            )
            continue
        if len(cells) > width:
            result.errors.append(
                RowError(
                    source_file=str(file_path),
                    line_no=line_no,
                    code="E_PARSE_EXTRA_COLUMN",
                    detail=f"字段数多于表头列数（表头 {width} 列，实际 {len(cells)} 列）",
                    raw=_row_text(cells),
                )
            )
            continue
        if not values.get("record_id"):
            result.errors.append(
                RowError(
                    source_file=str(file_path),
                    line_no=line_no,
                    code="E_PARSE_EMPTY_FIELD",
                    detail="记录编号为空",
                    raw=_row_text(cells),
                )
            )
            continue
        # 同文件内重复 record_id（遗留补齐，任务 8）：**后出现行**报
        # E_DUPLICATE_RECORD_ID（带行号，不丢弃首条）；跨文件 / 跨源的同编号
        # 冲突由判定内核的合并节点（engine/merge.py）按「接口为准、文件补缺、
        # 冲突拒判」处理，不在本函数职责内。
        if values["record_id"] in seen_record_ids:
            result.errors.append(
                RowError(
                    source_file=str(file_path),
                    line_no=line_no,
                    code="E_DUPLICATE_RECORD_ID",
                    detail=(
                        f"记录编号 {values['record_id']} 已在此前出现 —— "
                        "首条保留参与判定，后出现行不参与（按记录编号去重后重新投递，"
                        "或交合并节点核对两侧内容）"
                    ),
                    raw=_row_text(cells),
                )
            )
            continue
        seen_record_ids.add(values["record_id"])
        if not values.get("ward_code"):
            result.errors.append(
                RowError(
                    source_file=str(file_path),
                    line_no=line_no,
                    code="E_PARSE_EMPTY_FIELD",
                    detail="病区编码为空且无法从上一行回填",
                    raw=_row_text(cells),
                )
            )
            continue
        try:
            occurred_at, minute_precision = parse_time(values.get("occurred_at", ""))
        except ValueError as exc:
            result.errors.append(
                RowError(
                    source_file=str(file_path),
                    line_no=line_no,
                    code="E_PARSE_BAD_TIME",
                    detail=str(exc),
                    raw=_row_text(cells),
                )
            )
            continue
        text = values.get("text", "")
        marker = _plan_marker(text)
        result.records.append(
            ExecutionRecord(
                record_id=values["record_id"],
                inpatient_no=values.get("inpatient_no", ""),
                ward_code=values["ward_code"],
                record_type=values.get("record_type", ""),
                occurred_at=occurred_at,
                staff_id=values.get("staff_id", ""),
                staff_name=values.get("staff_name", ""),
                staff_title=values.get("staff_title", ""),
                text=text,
                source_file=str(file_path),
                source_line=line_no,
                minute_precision=minute_precision,
                needs_semantic=bool(marker),
                semantic_hint=marker,
            )
        )
    return result


def read_duty_slots(path: str | pathlib.Path) -> tuple[list[DutySlot], list[RowError], str]:
    """读一份排班表，返回排班槽位 + 错误清单。"""
    file_path = pathlib.Path(path)
    if not file_path.exists():
        raise IngestError("E_FILE_NOT_FOUND", str(file_path))
    if file_path.suffix.lower() == ".xlsx":
        raw_rows, encoding, _total = _read_xlsx_rows(file_path)
    else:
        raw_rows, encoding, _total = _read_csv_rows(file_path)
    if not raw_rows:
        raise IngestError("E_NO_HEADER", f"{file_path} 为空文件")

    header_index, mapping = _find_header(raw_rows, ROSTER_COLUMN_ALIASES, ROSTER_REQUIRED)
    slots: list[DutySlot] = []
    errors: list[RowError] = []
    for offset, cells in enumerate(raw_rows[header_index + 1 :], start=header_index + 2):
        if all(_normalize(cell) == "" for cell in cells):
            continue
        values = {
            field_name: (_normalize(cells[index]) if index < len(cells) else "")
            for field_name, index in mapping.items()
        }
        if not values.get("staff_id"):
            errors.append(
                RowError(
                    source_file=str(file_path),
                    line_no=offset,
                    code="E_PARSE_EMPTY_FIELD",
                    detail="工号为空（排班槽位的绑定键，不做默认值兜底）",
                    raw=_row_text(cells),
                )
            )
            continue
        try:
            day = dt.date.fromisoformat(values["day"])
        except ValueError as exc:
            errors.append(
                RowError(
                    source_file=str(file_path),
                    line_no=offset,
                    code="E_PARSE_BAD_TIME",
                    detail=f"日期无法解析：{values.get('day', '')}",
                    raw=_row_text(cells),
                )
            )
            continue
        try:
            is_workday = _parse_bool(values.get("is_workday", ""), "是否工作日")
        except ValueError as exc:
            errors.append(
                RowError(
                    source_file=str(file_path),
                    line_no=offset,
                    code="E_PARSE_BAD_BOOL",
                    detail=str(exc),
                    raw=_row_text(cells),
                )
            )
            continue
        slots.append(
            DutySlot(
                ward_code=values.get("ward_code", ""),
                day=day,
                staff_id=values.get("staff_id", ""),
                staff_name=values.get("staff_name", ""),
                staff_level=values.get("staff_level", ""),
                is_workday=is_workday,
                shift=values.get("shift", ""),
                source_file=str(file_path),
                source_line=offset,
            )
        )
    return slots, errors, encoding


def default_roster_for(sample_path: str | pathlib.Path) -> Optional[pathlib.Path]:
    """样例同目录下的默认排班表（文件投递常把执行记录与排班一起丢进来）。"""
    candidate = pathlib.Path(sample_path).parent / "ward_duty_roster.csv"
    return candidate if candidate.exists() else None


# ---------------------------------------------------------------------------
# 任务 7：目录级读取 read_inbox —— inbox/{ward_code}/{period}/ 聚合 xlsx 与 csv
# ---------------------------------------------------------------------------

#: 排班表文件命名约定（与 default_roster_for 一致）
ROSTER_FILE_PREFIX = "ward_duty_roster"


@dataclass
class InboxResult:
    """一次目录级读取的产物：多文件聚合 + 逐文件报错隔离 + 批次摘要计数。

    坏行绝不静默丢：``errors``（记录文件）与 ``roster_errors``（排班文件）都带
    行号与原因码；**文件级**致命错误（编码不可解 / 无表头）用 ``line_no=0`` 表示，
    只影响该文件，同目录其他文件照常解析。
    """

    records: list[ExecutionRecord] = field(default_factory=list)
    errors: list[RowError] = field(default_factory=list)
    duty_slots: list[DutySlot] = field(default_factory=list)
    roster_errors: list[RowError] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    #: 逐文件摘要：{file, kind, encoding, total_lines, ok_lines, failed_lines}
    per_file: list[dict] = field(default_factory=list)

    @property
    def failed_lines(self) -> int:
        """批次摘要「解析失败 N 行」总计数（行级 + 文件级）。"""
        return len(self.errors) + len(self.roster_errors)

    def summary(self) -> dict:
        return {
            "files": list(self.files),
            "file_count": len(self.files),
            "ok_records": len(self.records),
            "ok_duty_slots": len(self.duty_slots),
            "failed_lines": self.failed_lines,
            "per_file": [dict(item) for item in self.per_file],
        }


def _is_roster_file(path: pathlib.Path) -> bool:
    return path.name.startswith(ROSTER_FILE_PREFIX)


def read_inbox(
    inbox_dir: str | pathlib.Path, ward_code: str, period: str
) -> InboxResult:
    """目录级入口：聚合 ``inbox_dir/{ward_code}/{period}/`` 下的 xlsx 与 csv。

    * 逐文件报错隔离：单个文件坏（编码 / 表头 / 坏行）不影响其他文件；
    * 排班表（``ward_duty_roster.*``）自动识别，进 ``duty_slots``；
    * 批次摘要带「解析失败 N 行」计数（行级 + 文件级），绝不静默丢行。
    """
    base = pathlib.Path(inbox_dir) / ward_code / period
    if not base.exists() or not base.is_dir():
        raise IngestError("E_FILE_NOT_FOUND", f"投递目录不存在：{base}")
    candidates = sorted(
        p
        for p in base.iterdir()
        if p.is_file()
        and p.suffix.lower() in (".csv", ".xlsx")
        and not p.name.startswith("~$")  # Excel 临时锁文件
    )
    result = InboxResult(files=[str(p) for p in candidates])

    for path in candidates:
        kind = "roster" if _is_roster_file(path) else "records"
        entry: dict = {"file": str(path), "kind": kind, "encoding": "", "total_lines": 0, "ok_lines": 0, "failed_lines": 0}
        result.per_file.append(entry)
        try:
            if kind == "roster":
                slots, errors, encoding = read_duty_slots(path)
                result.duty_slots.extend(slots)
                result.roster_errors.extend(errors)
                entry.update(encoding=encoding, ok_lines=len(slots), failed_lines=len(errors))
            else:
                parsed = read_records(path)
                result.records.extend(parsed.records)
                result.errors.extend(parsed.errors)
                entry.update(
                    encoding=parsed.encoding,
                    total_lines=parsed.total_lines,
                    ok_lines=len(parsed.records),
                    failed_lines=parsed.failed_lines,
                )
        except IngestError as exc:
            # 文件级致命错误：进错误清单（line_no=0），该文件隔离，其他文件照常
            target = result.roster_errors if kind == "roster" else result.errors
            target.append(
                RowError(
                    source_file=str(path),
                    line_no=0,
                    code=exc.code,
                    detail=f"文件级错误：{exc.detail}",
                )
            )
            entry["failed_lines"] = entry.get("failed_lines", 0) + 1
    return result


class FileDropAdapter:
    """文件投递适配器（实现 ExecutionAdapter 协议三方法）。

    目录级读取；失败不抛异常中断整批——目录不存在 / 文件全坏都收敛为
    带错误码的 FetchResult（错误清单），批次摘要可显示「解析失败 N 行」。
    """

    def __init__(self, inbox_dir: str | pathlib.Path) -> None:
        self._inbox_dir = pathlib.Path(inbox_dir)

    def fetch_records(self, ward_code: str, period: str) -> FetchResult:
        source = str(self._inbox_dir / ward_code / period)
        try:
            inbox = read_inbox(self._inbox_dir, ward_code, period)
        except IngestError as exc:
            return FetchResult(
                kind=KIND_RECORDS,
                errors=[RowError(source, 0, exc.code, exc.detail)],
                source_file=source,
            )
        return FetchResult(
            kind=KIND_RECORDS,
            data=inbox.records,
            errors=inbox.errors,
            source_file=source,
            partial_failure=bool(inbox.errors),
        )

    def fetch_duty_slots(self, ward_code: str, period: str) -> FetchResult:
        source = str(self._inbox_dir / ward_code / period)
        try:
            inbox = read_inbox(self._inbox_dir, ward_code, period)
        except IngestError as exc:
            return FetchResult(
                kind=KIND_DUTY_SLOTS,
                errors=[RowError(source, 0, exc.code, exc.detail)],
                source_file=source,
            )
        return FetchResult(
            kind=KIND_DUTY_SLOTS,
            data=inbox.duty_slots,
            errors=inbox.roster_errors,
            source_file=source,
            partial_failure=bool(inbox.roster_errors),
        )

    def fetch_operations(self, period_start: dt.datetime, period_end: dt.datetime) -> FetchResult:
        """文件投递不提供手术事件（走 HIS 视图）。"""
        return FetchResult(
            kind=KIND_OPERATIONS,
            errors=[
                RowError(
                    str(self._inbox_dir),
                    0,
                    "E_SOURCE_UNSUPPORTED",
                    "文件投递不提供手术事件，请改用 HIS 视图（HIS_PKG_OPERATION）",
                )
            ],
            source_file=str(self._inbox_dir),
        )
