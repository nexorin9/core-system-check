"""任务 25：列级能力探测——缺列 / 缺精度时相关条款判不可判定。

覆盖：缺级别列样本 → CS-R03/R04 在降级清单且其他条款不在；时间只到小时 →
CS-R09 在降级清单；能力齐备时无条款被误降级；**无列被静默填默认值**
（同一缺列样本断言记录字段为空而非伪造值）。
"""

from __future__ import annotations

import datetime as dt
import pathlib

import pytest

from core_system_check.adapters import capability as cap
from core_system_check.adapters.base import FetchResult, OperationEvent
from core_system_check.adapters.capability import (
    CapabilityReport,
    degrade_clauses,
    merge_reports,
    probe_file,
    probe_operations,
    probe_records,
    probe_slots,
)
from core_system_check.adapters.file_drop import read_duty_slots, read_records
from core_system_check.clauses.catalog import Catalog, Clause

ROOT = pathlib.Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "samples" / "ward_round_export.csv"
ROSTER_SAMPLE = ROOT / "tests" / "samples" / "ward_duty_roster.csv"

RECORD_CSV = """病区编码,记录编号,住院号,记录类型,发生时间,医师工号,医师姓名,医师职称,记录正文
WARD01,RD-1,IP-1,查房,2026-03-02 08:30,10023,张伟,主任医师,查房记录：一般情况可。
WARD01,RD-2,IP-2,查房,2026-03-02 15:40,10024,李静,主治医师,查房记录：复查电解质。
"""

ROSTER_WITH_LEVEL = """病区编码,日期,工号,姓名,职称,级别,是否工作日,班次
WARD01,2026-03-02,10023,张伟,主任医师,高,是,白班
"""

ROSTER_NO_LEVEL = """病区编码,日期,工号,姓名,职称,是否工作日,班次
WARD01,2026-03-02,10023,张伟,主任医师,是,白班
"""


def _clause(code: str, needs: tuple[str, ...]) -> Clause:
    return Clause(
        clause_code=code,
        basis_doc="domain/corpus/records/core_systems_18.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="测试条款",
        clause_text="测试用条款原文",
        operator="daily_frequency",
        threshold=1,
        workday=None,
        fixability="manual",
        needs=needs,
    )


@pytest.fixture()
def catalog() -> Catalog:
    """14 条款场景的代表性子集（目录在扩写中，这里自带构造，不依赖中间态）。"""
    return Catalog(
        rule_set="v1",
        clauses=(
            _clause("CS-R01", ("duty_roster", "is_workday")),
            _clause("CS-R02", ("duty_roster", "is_workday")),
            _clause("CS-R03", ("staff_level", "is_workday")),
            _clause("CS-R04", ("staff_level", "is_workday")),
            _clause("CS-R05", ("operation_event",)),
            _clause("CS-R09", ("minute_precision",)),
            _clause("CS-R14", ("semantic_channel",)),
        ),
    )


def _write(tmp_path: pathlib.Path, name: str, text: str) -> pathlib.Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _full_report(tmp_path, roster_text: str, minute_precision: bool = True):
    """记录 + 排班 + 手术 + 语义通道的完整能力（除排班文本外全齐）。"""
    records_csv = RECORD_CSV if minute_precision else RECORD_CSV.replace("08:30", "08").replace("15:40", "15")
    rec_path = _write(tmp_path, "records.csv", records_csv)
    roster_path = _write(tmp_path, "roster.csv", roster_text)
    op = OperationEvent(
        operation_no="OP-1",
        staff_id="10023",
        started_at=dt.datetime(2026, 3, 2, 9, 0),
        ended_at=dt.datetime(2026, 3, 2, 11, 0),
        is_emergency=False,
    )
    return merge_reports(
        probe_file(rec_path),
        probe_file(roster_path),
        probe_operations([op]),
        CapabilityReport(source="semantic", features=frozenset({"semantic_channel"})),
    )


# ---------------------------------------------------------------------------
# 缺级别列 → CS-R03/R04 降级，其他条款不受牵连
# ---------------------------------------------------------------------------


def test_missing_level_column_degrades_only_r03_r04(tmp_path, catalog):
    report = _full_report(tmp_path, ROSTER_NO_LEVEL)
    assert "staff_level" in report.missing_columns

    result = degrade_clauses(catalog, report)
    assert result.partial_failure is True
    assert result.affected_clauses() == ("CS-R03", "CS-R04")
    # 其他条款照常判定（不在降级清单）
    assert "CS-R01" in result.undegraded
    assert "CS-R02" in result.undegraded
    assert "CS-R05" in result.undegraded
    assert "CS-R09" in result.undegraded
    assert "CS-R14" in result.undegraded
    # 降级条款带 reason_code 与待人工 verdict
    for item in result.degraded:
        assert item.reason_code == "E_CAPABILITY_MISSING"
        assert item.verdict == "待人工"
        assert "staff_level" in item.missing


# ---------------------------------------------------------------------------
# 时间只到小时 → CS-R09 降级
# ---------------------------------------------------------------------------


def test_hour_only_precision_degrades_only_r09(tmp_path, catalog):
    report = _full_report(tmp_path, ROSTER_WITH_LEVEL, minute_precision=False)
    assert report.time_precision == "hour"

    result = degrade_clauses(catalog, report)
    assert result.affected_clauses() == ("CS-R09",)
    assert "CS-R01" in result.undegraded and "CS-R03" in result.undegraded


# ---------------------------------------------------------------------------
# 能力齐备 → 无条款被误降级
# ---------------------------------------------------------------------------


def test_full_capability_no_degradation(tmp_path, catalog):
    report = _full_report(tmp_path, ROSTER_WITH_LEVEL)
    result = degrade_clauses(catalog, report)
    assert result.partial_failure is False
    assert result.degraded == ()
    assert set(result.undegraded) == {"CS-R01", "CS-R02", "CS-R03", "CS-R04", "CS-R05", "CS-R09", "CS-R14"}


# ---------------------------------------------------------------------------
# 缺列绝不填默认值
# ---------------------------------------------------------------------------


def test_missing_level_never_filled_with_default(tmp_path):
    """同一缺列样本：排班行的 staff_level 为空串而非伪造值，探测如实报缺列。"""
    roster_path = _write(tmp_path, "roster.csv", ROSTER_NO_LEVEL)
    slots, errors, _encoding = read_duty_slots(roster_path)
    assert len(slots) == 1
    fabricated_defaults = {"高", "中", "低", "未知", "默认", "default", "unknown", "医师"}
    assert slots[0].staff_level == ""
    assert slots[0].staff_level not in fabricated_defaults

    report = probe_file(roster_path)
    assert "staff_level" in report.missing_columns
    assert "staff_level" not in report.has_columns


def test_missing_record_column_not_fabricated(tmp_path):
    """记录文件缺「职称」列：staff_title 为空串，不伪造。"""
    csv_text = """病区编码,记录编号,住院号,记录类型,发生时间,医师工号,医师姓名,记录正文
WARD01,RD-1,IP-1,查房,2026-03-02 08:30,10023,张伟,查房记录
"""
    path = _write(tmp_path, "records.csv", csv_text)
    parsed = read_records(path)
    assert parsed.records[0].staff_title == ""
    report = probe_file(path)
    assert "staff_title" in report.missing_columns


# ---------------------------------------------------------------------------
# 目录 needs 消费：静态表未列入的条款走 needs 字段
# ---------------------------------------------------------------------------


def test_unmapped_clause_consumes_catalog_needs(tmp_path):
    custom = Catalog(rule_set="v1", clauses=(_clause("CS-R99", ("staff_level", "is_workday")),))
    report = _full_report(tmp_path, ROSTER_NO_LEVEL)
    result = degrade_clauses(custom, report)
    assert result.affected_clauses() == ("CS-R99",)


def test_unknown_need_degrades_conservatively(tmp_path):
    custom = Catalog(rule_set="v1", clauses=(_clause("CS-R98", ("not_in_vocabulary",)),))
    report = _full_report(tmp_path, ROSTER_WITH_LEVEL)
    result = degrade_clauses(custom, report)
    assert result.affected_clauses() == ("CS-R98",)


# ---------------------------------------------------------------------------
# 真实样例探测 + 降级结果接入 FetchResult
# ---------------------------------------------------------------------------


def test_probe_real_samples():
    """真实形态样例：记录文件无级别列（如实报缺），排班文件有级别列。"""
    rec_report = probe_file(SAMPLE)
    assert "record_id" in rec_report.has_columns
    assert "ward_code" in rec_report.has_columns
    # 样例含「2026-03-04 08」只到小时的行 → 保守记 hour
    assert rec_report.time_precision == "hour"

    roster_report = probe_file(ROSTER_SAMPLE)
    assert "staff_level" in roster_report.has_columns
    assert "duty_roster" in roster_report.features

    merged = merge_reports(rec_report, roster_report)
    assert "staff_level" in merged.has_columns
    assert "duty_roster" in merged.features


def test_probe_records_and_slots_helpers():
    parsed = read_records(SAMPLE)
    report = probe_records(parsed.records, source=str(SAMPLE))
    assert report.time_precision == "hour"  # 样例混有小时级时间

    slots, _errors, _enc = read_duty_slots(ROSTER_SAMPLE)
    slot_report = probe_slots(slots, source=str(ROSTER_SAMPLE))
    assert "duty_roster" in slot_report.features
    assert "is_workday" in slot_report.has_columns


def test_degradation_feeds_fetch_result_marker(tmp_path, catalog):
    report = _full_report(tmp_path, ROSTER_NO_LEVEL)
    degradation = degrade_clauses(catalog, report)
    result = FetchResult(
        kind="records",
        data=[],
        partial_failure=degradation.partial_failure,
        affected_clauses=degradation.affected_clauses(),
    )
    summary = result.summary()
    assert summary["partial_failure"] is True
    assert summary["affected_clauses"] == ["CS-R03", "CS-R04"]
    assert degradation.summary()["degraded_detail"][0]["reason_code"] == "E_CAPABILITY_MISSING"