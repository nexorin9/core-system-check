"""任务 26：三路一致性测试（conformance）。

同一份数据造三路输入（csv 一份 / EMR 响应 JSON 由同数据生成 / HIS 行由同数据
生成，生成器在本测试夹具里），经 FileDropAdapter / EmrApiAdapter(MockTransport) /
HisDbAdapter(替身连接) 三路加载后按 record_id / (ward, date, shift) / operation_no
对齐，逐字段比较。差异断言能指出具体字段与来源形态，不得只报「不相等」。
"""

from __future__ import annotations

import json
import pathlib

import httpx
import pytest

from core_system_check.adapters.base import ExecutionAdapter
from core_system_check.adapters.conformance import check_conformance
from core_system_check.adapters.emr_api import EmrApiAdapter
from core_system_check.adapters.file_drop import FileDropAdapter
from core_system_check.adapters.his_db import HisDbAdapter

RECORD_HEADER = "病区编码,记录编号,住院号,记录类型,发生时间,医师工号,医师姓名,医师职称,记录正文"
ROSTER_HEADER = "病区编码,日期,工号,姓名,职称,级别,是否工作日,班次"

# ---------------------------------------------------------------------------
# 生成器：同一份数据的三种形态
# ---------------------------------------------------------------------------

DATASET_RECORDS = [
    {"record_id": "RD-C1", "inpatient_no": "IP-1", "ward_code": "WARD01", "record_type": "查房", "occurred_at": "2026-03-02 08:30", "staff_id": "10023", "staff_name": "张伟", "staff_title": "主任医师", "text": "查房记录：一"},
    {"record_id": "RD-C2", "inpatient_no": "IP-2", "ward_code": "WARD01", "record_type": "查房", "occurred_at": "2026-03-02 15:00", "staff_id": "10024", "staff_name": "李静", "staff_title": "主治医师", "text": "查房记录：二"},
]
DATASET_SLOTS = [
    {"ward_code": "WARD01", "day": "2026-03-02", "staff_id": "10023", "staff_name": "张伟", "staff_title": "主任医师", "staff_level": "高", "is_workday": "是", "shift": "白班"},
    {"ward_code": "WARD01", "day": "2026-03-03", "staff_id": "10024", "staff_name": "李静", "staff_title": "主治医师", "staff_level": "中", "is_workday": "是", "shift": "白班"},
]
DATASET_OPS = [
    {"operation_no": "OP-C1", "staff_id": "10023", "started_at": "2026-03-02 09:00", "ended_at": "2026-03-02 11:00", "is_emergency": "否"},
]


def _records_csv(rows: list[dict], multi_header: bool = False, drop_title: bool = False) -> str:
    lines = []
    if multi_header:
        lines.append("XX市第一人民医院 病区执行记录导出表")
        lines.append("导出期间：2026-03  病区：心内一病区（WARD01）")
    header = RECORD_HEADER
    if drop_title:
        header = ",".join(col for col in header.split(",") if col != "医师职称")
    lines.append(header)
    for row in rows:
        cells = []
        for col in header.split(","):
            field = {"病区编码": "ward_code", "记录编号": "record_id", "住院号": "inpatient_no", "记录类型": "record_type", "发生时间": "occurred_at", "医师工号": "staff_id", "医师姓名": "staff_name", "医师职称": "staff_title", "记录正文": "text"}[col]
            cells.append(str(row.get(field, "")))
        lines.append(",".join(cells))
    return "\n".join(lines) + "\n"


def _records_json(rows: list[dict], drop_title: bool = False) -> list[dict]:
    """EMR 响应 JSON：同数据，时间转 ISO 8601（T 分隔）。"""
    out = []
    for row in rows:
        item = dict(row)
        item["occurred_at"] = row["occurred_at"].replace(" ", "T") + ":00"
        if drop_title:
            item.pop("staff_title", None)
        out.append(item)
    return out


def _roster_csv(rows: list[dict], dirty_index: int = -1) -> str:
    lines = [ROSTER_HEADER]
    for index, row in enumerate(rows):
        cells = [row["ward_code"], row["day"], row["staff_id"], row["staff_name"], row["staff_title"], row["staff_level"], row["is_workday"], row["shift"]]
        if index == dirty_index:
            cells[6] = "大概"  # 非法布尔
        lines.append(",".join(cells))
    return "\n".join(lines) + "\n"


# -- HIS 替身连接（仅测试数据层；产品代码保留真实 DB-API 协议边界） ------------


class _FakeOutCursor:
    def __init__(self, columns, rows):
        self.column_names = columns
        self._rows = rows

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self.description = None
        self._rows = []

    def callfunc(self, name, cursor_type, *params):
        key = "roster" if "DUTY_ROSTER" in name else "operations"
        columns, rows = self._conn.results[key]
        return _FakeOutCursor(columns, rows)

    def execute(self, sql, bind=None):
        key = "roster" if "v_his_duty_roster" in sql else "operations"
        columns, rows = self._conn.results[key]
        self.description = [(col,) for col in columns]
        self._rows = rows

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _FakeConnection:
    def __init__(self, results):
        self.results = results

    def cursor(self):
        return _FakeCursor(self)

    def close(self):
        pass


ROSTER_COLS = ["WARD_CODE", "DAY", "STAFF_ID", "STAFF_NAME", "STAFF_TITLE", "STAFF_LEVEL", "IS_WORKDAY", "SHIFT"]
OP_COLS = ["OPERATION_NO", "STAFF_ID", "STARTED_AT", "ENDED_AT", "IS_EMERGENCY"]


def _his_results(slots: list[dict], ops: list[dict], dirty_index: int = -1) -> dict:
    slot_rows = []
    for index, row in enumerate(slots):
        values = [row["ward_code"], row["day"], row["staff_id"], row["staff_name"], row["staff_title"], row["staff_level"], row["is_workday"], row["shift"]]
        if index == dirty_index:
            values[6] = "大概"
        slot_rows.append(tuple(values))
    op_rows = [tuple(op[k] for k in ("operation_no", "staff_id", "started_at", "ended_at", "is_emergency")) for op in ops]
    return {"roster": (ROSTER_COLS, slot_rows), "operations": (OP_COLS, op_rows)}


# ---------------------------------------------------------------------------
# 三路装配
# ---------------------------------------------------------------------------


def _build_adapters(
    tmp_path: pathlib.Path,
    records_text: str,
    records_json: list[dict],
    slots: list[dict],
    ops: list[dict],
    roster_dirty_index: int = -1,
):
    inbox = tmp_path / "inbox" / "WARD01" / "2026-03"
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "records.csv").write_text(records_text, encoding="utf-8")
    (inbox / "ward_duty_roster.csv").write_text(_roster_csv(slots, roster_dirty_index), encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"records": records_json})

    file_drop = FileDropAdapter(tmp_path / "inbox")
    emr = EmrApiAdapter(base_url="https://emr.test", token="TOK", transport=httpx.MockTransport(handler))
    his = HisDbAdapter(
        connection_factory=lambda: _FakeConnection(_his_results(slots, ops, roster_dirty_index)),
        dsn="DSN",
        password="PWD",
    )
    return {"file_drop": file_drop, "emr_api": emr, "his_db": his}


# ---------------------------------------------------------------------------
# 正常样本：三路逐字段相等
# ---------------------------------------------------------------------------


def test_normal_sample_field_equal_across_routes(tmp_path):
    adapters = _build_adapters(
        tmp_path,
        _records_csv(DATASET_RECORDS),
        _records_json(DATASET_RECORDS),
        DATASET_SLOTS,
        DATASET_OPS,
    )
    report = check_conformance(adapters, "WARD01", "2026-03")

    assert report.consistent is True
    assert report.differences == []
    # 形态不对称如实记录：EMR 无排班/手术、HIS 无执行记录、文件投递无手术
    assert set(report.asymmetries) == {
        ("file_drop", "operations"),
        ("emr_api", "duty_slots"),
        ("emr_api", "operations"),
        ("his_db", "records"),
    }
    # 对齐数量：记录 2=2，排班 2=2，手术 1（仅 his 提供）
    assert len(report.route_samples["file_drop"].records) == 2
    assert len(report.route_samples["emr_api"].records) == 2
    assert len(report.route_samples["file_drop"].duty_slots) == 2
    assert len(report.route_samples["his_db"].duty_slots) == 2
    assert len(report.route_samples["his_db"].operations) == 1
    # 来源标识单独呈现，不算字段差异
    assert report.route_samples["file_drop"].records[0].source_file.endswith("records.csv")
    assert report.route_samples["emr_api"].records[0].source_file.startswith("emr_api:")


# ---------------------------------------------------------------------------
# 多表头样本：三路仍逐字段相等
# ---------------------------------------------------------------------------


def test_multi_header_sample_consistent(tmp_path):
    adapters = _build_adapters(
        tmp_path,
        _records_csv(DATASET_RECORDS, multi_header=True),
        _records_json(DATASET_RECORDS),
        DATASET_SLOTS,
        DATASET_OPS,
    )
    report = check_conformance(adapters, "WARD01", "2026-03")
    assert report.consistent is True
    # 多表头下 csv 物理行号后移（来源标识差异被排除在字段比对之外）
    assert report.route_samples["file_drop"].records[0].source_line == 4
    assert report.route_samples["emr_api"].records[0].source_line == 1


# ---------------------------------------------------------------------------
# 脏行样本：坏行在各提供路都被报出，行号语义如实呈现
# ---------------------------------------------------------------------------


def test_dirty_row_reported_on_providing_routes(tmp_path):
    dirty = {"record_id": "RD-DIRTY", "inpatient_no": "IP-9", "ward_code": "WARD01", "record_type": "查房", "occurred_at": "2026-03-02 上午", "staff_id": "10025", "staff_name": "王强", "staff_title": "住院医师", "text": "时间非法的脏行"}
    records = DATASET_RECORDS + [dirty]
    adapters = _build_adapters(
        tmp_path,
        _records_csv(records),
        _records_json(records),
        DATASET_SLOTS,
        DATASET_OPS,
        roster_dirty_index=1,  # 排班第二行布尔非法
    )
    report = check_conformance(adapters, "WARD01", "2026-03")

    # 记录脏行：file_drop 与 emr 两路都报出，特征（RD-DIRTY）一致；
    # 行号语义不同（csv 物理行 vs 响应行序）——如实断言差异并说明
    fd_bad = [e for e in report.bad_rows["file_drop"] if "RD-DIRTY" in e.raw]
    emr_bad = [e for e in report.bad_rows["emr_api"] if "RD-DIRTY" in e.raw]
    assert len(fd_bad) == 1 and fd_bad[0].code == "E_PARSE_BAD_TIME"
    assert len(emr_bad) == 1 and emr_bad[0].code == "E_PARSE_BAD_TIME"
    assert fd_bad[0].line_no == 4  # csv：表头 1 行 + 2 条正常行后的物理行号
    assert emr_bad[0].line_no == 3  # EMR：响应 records 列表第 3 行（1 基行序，语义与 csv 不同）
    # his 路不提供执行记录 → 不对称，不伪造坏行
    assert ("his_db", "records") in report.asymmetries

    # 排班脏行：file_drop 与 his 两路都报出 E_PARSE_BAD_BOOL
    fd_roster_bad = [e for e in report.bad_rows["file_drop"] if e.code == "E_PARSE_BAD_BOOL"]
    his_roster_bad = [e for e in report.bad_rows["his_db"] if e.code == "E_PARSE_BAD_BOOL"]
    assert len(fd_roster_bad) == 1 and len(his_roster_bad) == 1


# ---------------------------------------------------------------------------
# 缺列样本：三路逐字段相等（缺失字段如实为空，不伪造）
# ---------------------------------------------------------------------------


def test_missing_column_sample_field_equal(tmp_path):
    adapters = _build_adapters(
        tmp_path,
        _records_csv(DATASET_RECORDS, drop_title=True),
        _records_json(DATASET_RECORDS, drop_title=True),
        DATASET_SLOTS,
        DATASET_OPS,
    )
    report = check_conformance(adapters, "WARD01", "2026-03")
    assert report.consistent is True
    # 缺「职称」列：两路 staff_title 都是空串（未被填默认值）
    for route in ("file_drop", "emr_api"):
        for record in report.route_samples[route].records:
            assert record.staff_title == ""
            assert record.staff_title not in {"未知", "default", "主任医师"}


# ---------------------------------------------------------------------------
# 故意不一致样本：差异断言指出具体字段与来源形态
# ---------------------------------------------------------------------------


def test_intentional_indifference_reports_field_and_routes(tmp_path):
    wrong_json = _records_json(DATASET_RECORDS)
    wrong_json[0]["staff_name"] = "张三"  # 故意与 csv 不一致
    wrong_json[1]["occurred_at"] = wrong_json[1]["occurred_at"].replace("T15:00:00", "T15:01:00")

    adapters = _build_adapters(
        tmp_path,
        _records_csv(DATASET_RECORDS),
        wrong_json,
        DATASET_SLOTS,
        DATASET_OPS,
    )
    report = check_conformance(adapters, "WARD01", "2026-03")

    assert report.consistent is False
    by_field = {}
    for diff in report.differences:
        by_field.setdefault((diff.key, diff.field), diff)

    name_diff = by_field[("RD-C1", "staff_name")]
    assert name_diff.values == {"emr_api": "张三", "file_drop": "张伟"}
    assert set(name_diff.absent_routes) == set()
    rendered = name_diff.render()
    assert "staff_name" in rendered and "emr_api" in rendered and "file_drop" in rendered

    time_diff = by_field[("RD-C2", "occurred_at")]
    assert time_diff.values["file_drop"].hour == 15 and time_diff.values["file_drop"].minute == 0
    assert time_diff.values["emr_api"].hour == 15 and time_diff.values["emr_api"].minute == 1
    # 摘要可显示
    summary = report.summary()
    assert summary["difference_count"] == 2
    assert any("staff_name" in line for line in summary["differences"])


# ---------------------------------------------------------------------------
# 协议一致性：三路 adapter 都实现 ExecutionAdapter
# ---------------------------------------------------------------------------


def test_three_routes_satisfy_adapter_protocol(tmp_path):
    adapters = _build_adapters(
        tmp_path,
        _records_csv(DATASET_RECORDS),
        _records_json(DATASET_RECORDS),
        DATASET_SLOTS,
        DATASET_OPS,
    )
    for route, adapter in adapters.items():
        assert isinstance(adapter, ExecutionAdapter), f"{route} 未实现适配协议"