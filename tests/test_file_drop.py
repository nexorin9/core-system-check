"""任务 7：文件投递读——多表头 / 合并单元格 / GB18030 / 坏行逐行报错 + xlsx + 目录级。

夹具纪律：xlsx 夹具用 openpyxl 在 tmp_path 现写现删；坏行行号断言与源文件一致；
批次摘要含「解析失败 N 行」计数；xlsx 与 csv 同数据同结果；目录级读取聚合多文件
且逐文件报错隔离。
"""

from __future__ import annotations

import datetime as dt
import pathlib

import pytest

from core_system_check.adapters.file_drop import (
    FileDropAdapter,
    read_inbox,
    read_records,
    read_duty_slots,
)
from core_system_check.errors import IngestError, all_codes

ROOT = pathlib.Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "samples" / "ward_round_export.csv"

HEADER = "病区编码,记录编号,住院号,记录类型,发生时间,医师工号,医师姓名,医师职称,记录正文"


def _write_csv(path: pathlib.Path, lines: list[str], encoding: str = "utf-8") -> pathlib.Path:
    path.write_text("\n".join(lines) + "\n", encoding=encoding)
    return path


def _write_xlsx(path: pathlib.Path, rows: list[list], merge_a2_a3: bool = False) -> pathlib.Path:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    if merge_a2_a3:
        ws.merge_cells("A2:A3")
    wb.save(path)
    wb.close()
    return path


# ---------------------------------------------------------------------------
# 多表头：取到正确表头行
# ---------------------------------------------------------------------------


def test_multi_header_rows_are_skipped(tmp_path):
    """抬头行 + 导出条件行 + 列名行：表头定位到列名行，数据行号从第 4 行起。"""
    path = _write_csv(
        tmp_path / "multi.csv",
        [
            "XX市第一人民医院 病区执行记录导出表",
            "导出期间：2026-03  病区：心内一病区（WARD01）",
            HEADER,
            "WARD01,RD-1,IP-1,查房,2026-03-02 08:30,10023,张伟,主任医师,正常行",
            "WARD01,RD-2,IP-2,查房,2026-03-03 09:00,10024,李静,主治医师,第二行",
        ],
    )
    parsed = read_records(path)
    assert len(parsed.records) == 2
    assert parsed.records[0].source_line == 4  # 行号与源文件一致
    assert parsed.records[1].source_line == 5


def test_multi_header_xlsx(tmp_path):
    """xlsx 同样跳过多表头。"""
    path = _write_xlsx(
        tmp_path / "multi.xlsx",
        [
            ["XX市第一人民医院 病区执行记录导出表"],
            ["导出期间：2026-03"],
            HEADER.split(","),
            ["WARD01", "RD-1", "IP-1", "查房", "2026-03-02 08:30", "10023", "张伟", "主任医师", "正常行"],
        ],
    )
    parsed = read_records(path)
    assert len(parsed.records) == 1
    assert parsed.records[0].record_id == "RD-1"


# ---------------------------------------------------------------------------
# GB18030 生僻字：不乱码（真实样例 + 现写现删的 xlsx 夹具）
# ---------------------------------------------------------------------------


def test_gb18030_rare_chars_not_mangled():
    """真实样例（GB18030）：扩展区汉字 䶮 / 𠀀 原样读出。"""
    parsed = read_records(SAMPLE)
    assert parsed.encoding == "gb18030"
    by_id = {r.record_id: r for r in parsed.records}
    rare = by_id["RD20260304006"]
    assert "\u4dae" in rare.staff_name  # 䶮
    assert "\U00020000" in rare.text  # 𠀀（扩展 B 区）


def test_xlsx_rare_chars_roundtrip(tmp_path):
    """xlsx 夹具含扩展区汉字：写入即读出，不乱码；测试后删除夹具。"""
    path = tmp_path / "rare.xlsx"
    try:
        _write_xlsx(
            path,
            [
                HEADER.split(","),
                ["WARD01", "RD-X1", "IP-X1", "查房", "2026-03-02 08:30", "10023", "王\u4dae", "主任医师", "𠀀 试验记录"],
            ],
        )
        parsed = read_records(path)
        assert parsed.records[0].staff_name == "王\u4dae"
        assert "\U00020000" in parsed.records[0].text
    finally:
        path.unlink(missing_ok=True)


def test_gb18030_encoded_fixture(tmp_path):
    """GB18030 编码的 csv 夹具（非 UTF-8）被嗅探并正确解码。"""
    path = tmp_path / "gb.csv"
    path.write_bytes(
        ("\n".join([HEADER, "WARD01,RD-1,IP-1,查房,2026-03-02 08:30,10023,王\u4dae,主任医师,𠀀 记录"]) + "\n").encode("gb18030")
    )
    parsed = read_records(path)
    assert parsed.encoding in {"gb18030", "gbk", "gb2312"}
    assert parsed.records[0].staff_name == "王\u4dae"


# ---------------------------------------------------------------------------
# 合并单元格：首列空值回填（xlsx 与 csv 同语义）
# ---------------------------------------------------------------------------


def test_xlsx_merged_cell_filled_down(tmp_path):
    """xlsx 合并单元格残留：病区编码沿用上一行，不填默认值。"""
    path = _write_xlsx(
        tmp_path / "merged.xlsx",
        [
            HEADER.split(","),
            ["WARD01", "RD-1", "IP-1", "查房", "2026-03-02 08:30", "10023", "张伟", "主任医师", "第一行"],
            [None, "RD-2", "IP-2", "查房", "2026-03-02 15:00", "10023", "张伟", "主任医师", "第二行（合并单元格）"],
        ],
        merge_a2_a3=True,
    )
    parsed = read_records(path)
    assert len(parsed.records) == 2
    assert parsed.records[1].ward_code == "WARD01"  # 回填而非丢弃 / 伪造


# ---------------------------------------------------------------------------
# 坏行逐行报错：行号与源文件一致，计入批次摘要
# ---------------------------------------------------------------------------


def test_bad_rows_reported_with_source_line_numbers(tmp_path):
    path = _write_csv(
        tmp_path / "dirty.csv",
        [
            HEADER,
            "WARD01,RD-1,IP-1,查房,2026-03-02 08:30,10023,张伟,主任医师,正常行",  # 行 2
            "",  # 行 3：空行跳过
            "WARD01,,IP-2,查房,2026-03-03 09:00,10024,李静,主治医师,记录编号缺失",  # 行 4
            "WARD01,RD-3,IP-3,查房,2026-03-03 上午,10024,李静,主治医师,时间非法",  # 行 5
        ],
    )
    parsed = read_records(path)
    assert len(parsed.records) == 1
    assert [(e.line_no, e.code) for e in parsed.errors] == [
        (4, "E_PARSE_EMPTY_FIELD"),
        (5, "E_PARSE_BAD_TIME"),
    ]
    assert parsed.failed_lines == 2
    assert parsed.summary()["failed_lines"] == 2


# ---------------------------------------------------------------------------
# 目录级读取：聚合多文件 + 逐文件报错隔离 + 摘要计数
# ---------------------------------------------------------------------------


def test_read_inbox_aggregates_files(tmp_path):
    inbox = tmp_path / "inbox" / "WARD01" / "2026-03"
    inbox.mkdir(parents=True)
    _write_csv(
        inbox / "records_a.csv",
        [HEADER, "WARD01,RD-1,IP-1,查房,2026-03-02 08:30,10023,张伟,主任医师,文件A行"],
    )
    _write_csv(
        inbox / "records_b.csv",
        [
            HEADER,
            "WARD01,RD-2,IP-2,查房,2026-03-03 09:00,10024,李静,主治医师,文件B正常行",
            "WARD01,,IP-3,查房,2026-03-03 09:00,10024,李静,主治医师,文件B坏行",
        ],
    )
    _write_csv(
        inbox / "ward_duty_roster.csv",
        [
            "病区编码,日期,工号,姓名,职称,级别,是否工作日,班次",
            "WARD01,2026-03-02,10023,张伟,主任医师,高,是,白班",
            "WARD01,2026-03-03,10024,李静,主治医师,中,是,白班",
        ],
    )
    # 无表头的坏文件：只影响它自己（文件级错误 line_no=0）
    _write_csv(inbox / "broken.csv", ["这是备注行", "另一行备注"])

    result = read_inbox(tmp_path / "inbox", "WARD01", "2026-03")
    assert len(result.records) == 2  # 文件 A + 文件 B 的正常行
    assert len(result.duty_slots) == 2
    assert result.failed_lines == 2  # 文件 B 坏行（行级）+ broken.csv（文件级）
    codes = sorted(e.code for e in result.errors)
    assert codes == ["E_NO_HEADER", "E_PARSE_EMPTY_FIELD"]
    file_level = [e for e in result.errors if e.line_no == 0]
    assert len(file_level) == 1
    assert file_level[0].code == "E_NO_HEADER"
    assert "broken.csv" in file_level[0].source_file

    summary = result.summary()
    assert summary["file_count"] == 4
    assert summary["failed_lines"] == 2
    assert summary["ok_records"] == 2
    # 逐文件摘要带计数
    per_file = {pathlib.Path(item["file"]).name: item for item in summary["per_file"]}
    assert per_file["records_a.csv"]["ok_lines"] == 1
    assert per_file["records_b.csv"]["failed_lines"] == 1
    assert per_file["broken.csv"]["failed_lines"] == 1


def test_read_inbox_missing_dir_raises():
    with pytest.raises(IngestError) as exc_info:
        read_inbox("does/not/exist", "WARD01", "2026-03")
    assert exc_info.value.code == "E_FILE_NOT_FOUND"


def test_read_inbox_mixed_encodings_same_result(tmp_path):
    """同数据：csv（GB18030）与 xlsx 两种形态解析结果逐字段一致。"""
    rows = [
        ["WARD01", "RD-1", "IP-1", "查房", "2026-03-02 08:30", "10023", "张伟", "主任医师", "同数据A"],
        ["WARD01", "RD-2", "IP-2", "会诊", "2026-03-02 15:00", "10024", "李静", "主治医师", "同数据B"],
    ]
    csv_path = tmp_path / "same.csv"
    csv_path.write_bytes(("\n".join([HEADER] + [",".join(r) for r in rows]) + "\n").encode("gb18030"))
    xlsx_path = _write_xlsx(tmp_path / "same.xlsx", [HEADER.split(",")] + rows)

    from_csv = read_records(csv_path)
    from_xlsx = read_records(xlsx_path)
    assert len(from_csv.records) == len(from_xlsx.records) == 2
    skip = {"source_file"}
    for a, b in zip(from_csv.records, from_xlsx.records):
        da = {k: getattr(a, k) for k in a.__dataclass_fields__ if k not in skip}
        db = {k: getattr(b, k) for k in b.__dataclass_fields__ if k not in skip}
        # 行号按各自文件计（xlsx 多表头偏移一致，这里数据从第 2 行起相同）
        assert da == db


# ---------------------------------------------------------------------------
# FileDropAdapter：协议三方法 + 失败收敛为错误清单
# ---------------------------------------------------------------------------


def test_file_drop_adapter_three_methods(tmp_path):
    inbox = tmp_path / "inbox" / "WARD01" / "2026-03"
    inbox.mkdir(parents=True)
    _write_csv(inbox / "records_a.csv", [HEADER, "WARD01,RD-1,IP-1,查房,2026-03-02 08:30,10023,张伟,主任医师,行"])
    _write_csv(
        inbox / "ward_duty_roster.csv",
        ["病区编码,日期,工号,姓名,职称,级别,是否工作日,班次", "WARD01,2026-03-02,10023,张伟,主任医师,高,是,白班"],
    )
    adapter = FileDropAdapter(tmp_path / "inbox")

    records = adapter.fetch_records("WARD01", "2026-03")
    assert records.kind == "records" and len(records.data) == 1

    slots = adapter.fetch_duty_slots("WARD01", "2026-03")
    assert slots.kind == "duty_slots" and len(slots.data) == 1
    assert slots.data[0].staff_level == "高"

    ops = adapter.fetch_operations(dt.datetime(2026, 3, 1), dt.datetime(2026, 3, 31))
    assert ops.kind == "operations"
    assert [e.code for e in ops.errors] == ["E_SOURCE_UNSUPPORTED"]


def test_file_drop_adapter_missing_dir_is_error_not_exception(tmp_path):
    adapter = FileDropAdapter(tmp_path / "nope")
    result = adapter.fetch_records("WARD01", "2026-03")
    assert result.data == []
    assert [e.code for e in result.errors] == ["E_FILE_NOT_FOUND"]


def test_capability_codes_registered():
    """任务 7 依赖的错误码均已登记（能力探测 / 形态不支持）。"""
    codes = set(all_codes())
    assert {"E_CAPABILITY_MISSING", "E_SOURCE_UNSUPPORTED", "E_FILE_NOT_FOUND", "E_NO_HEADER"} <= codes