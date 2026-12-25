"""任务 30：工作日历装载与口径缺失降级的可复核断言。

覆盖：日历内法定假日（2026 春节 2/15–23）与调休上班日（2026-02-14、2025-01-26）
查询正确；缺版本 → 相关日判定为口径未登记；超出快照覆盖年份（2027）同样标未登记；
离线快照标记随判定行落库（构造 snapshot 来源断言标记字段）；覆盖区间查询。
"""

from __future__ import annotations

import datetime as dt

import pytest

from core_system_check.adapters.base import DutySlot, ExecutionRecord
from core_system_check.clauses.catalog import load_catalog
from core_system_check.engine.calendar import (
    OFFLINE_SNAPSHOT_LABEL,
    UNREGISTERED_LABEL,
    EngineCalendar,
    calendar_years_for,
    years_in_period,
)
from core_system_check.engine.pipeline import run_records
from core_system_check.engine.verdicts import VERDICT_PENDING


@pytest.fixture(scope="module")
def calendar() -> EngineCalendar:
    return EngineCalendar.load([2025, 2026], offline=True)


# ---------------------------------------------------------------------------
# 覆盖区间查询：法定假日与调休上班日
# ---------------------------------------------------------------------------


def test_snapshot_covered_years(calendar):
    """仓库内置快照覆盖 2025 / 2026（其余年度 None = 口径未登记）。"""
    assert calendar.covered_years() == (2025, 2026)


def test_spring_festival_holidays_non_workday(calendar):
    """2026 春节法定假 2/15–23 全部为非工作日（含周中）。"""
    for day_no in range(15, 24):
        day = dt.date(2026, 2, day_no)
        assert calendar.is_workday(day) is False, f"{day} 应为非工作日"
        assert calendar.is_holiday(day) is True


def test_adjusted_workdays(calendar):
    """调休上班日算工作日：2026-02-14（周六补班）、2025-01-26（周日补班）。"""
    for day in (dt.date(2026, 2, 14), dt.date(2025, 1, 26)):
        assert calendar.is_workday(day) is True, f"{day} 调休上班日应为工作日"
        assert calendar.is_adjusted_workday(day) is True


def test_normal_weekday_and_weekend(calendar):
    """普通周一工作日、普通周六非工作日（无假期干扰的基准日）。"""
    assert calendar.is_workday(dt.date(2026, 3, 2)) is True   # 周一
    assert calendar.is_workday(dt.date(2026, 3, 7)) is False  # 周六（非调休）


def test_period_breakdown(calendar):
    """2026-02 区间查询：工作日含调休上班日、假日含春节、无未登记日。"""
    breakdown = calendar.period_breakdown(dt.date(2026, 2, 1), dt.date(2026, 2, 28))
    assert dt.date(2026, 2, 14) in breakdown["adjusted_workdays"]
    assert dt.date(2026, 2, 14) in breakdown["workdays"]
    assert dt.date(2026, 2, 16) in breakdown["holidays"]
    assert breakdown["uncovered"] == []
    assert breakdown["registered"] is True


# ---------------------------------------------------------------------------
# 降级纪律：版本缺失 / 未覆盖年度 → 口径未登记，不按默认工作日
# ---------------------------------------------------------------------------


def test_missing_version_unregistered(calendar):
    """缺版本（未装载日历）→ is_workday 返回 None，标记「口径未登记」。"""
    empty = EngineCalendar(None)
    assert empty.registered is False
    assert empty.is_workday(dt.date(2026, 2, 16)) is None
    marker = empty.row_marker(dt.date(2026, 2, 16))
    assert marker["label"] == UNREGISTERED_LABEL
    assert marker["reason_code"] == "E_CALENDAR_UNREGISTERED"


def test_uncovered_year_unregistered(calendar):
    """超出快照覆盖年份（2027）→ 同样标「口径未登记」。"""
    assert calendar.is_workday(dt.date(2027, 5, 10)) is None
    marker = calendar.row_marker(dt.date(2027, 5, 10))
    assert marker["registered"] is False
    assert marker["label"] == UNREGISTERED_LABEL
    assert marker["reason_code"] == "E_CALENDAR_UNREGISTERED"


def test_uncovered_year_judgment_goes_pending():
    """口径未登记的日期 → 频次判定进待人工 E_CALENDAR_UNREGISTERED（不按默认工作日）。"""
    catalog = load_catalog()
    day = dt.date(2027, 1, 4)  # 周一，但 2027 年口径未登记
    slot = DutySlot(
        ward_code="WARD01", day=day, staff_id="10023", staff_name="张伟",
        staff_level="高", is_workday=True, shift="白班", source_file="r.csv", source_line=2,
    )
    record = ExecutionRecord(
        record_id="R-1", inpatient_no="IP-1", ward_code="WARD01", record_type="查房",
        occurred_at=dt.datetime(2027, 1, 4, 8, 30), staff_id="10023", staff_name="张伟",
        staff_title="主任医师", text="查房记录", source_file="f.csv", source_line=3,
    )
    result = run_records([record], [slot], catalog=catalog, calendar=EngineCalendar.load([2025, 2026], offline=True))
    r01 = [row for row in result.verdict_rows if row.clause_code == "CS-R01"]
    assert r01, "应有 CS-R01 判定行"
    assert all(row.verdict == VERDICT_PENDING for row in r01)
    assert any(row.reason_code == "E_CALENDAR_UNREGISTERED" for row in r01)


# ---------------------------------------------------------------------------
# 离线快照标记随判定行落库
# ---------------------------------------------------------------------------


def test_snapshot_marker_on_verdict_rows():
    """快照来源（离线兜底）→ 判定行 operator_params 带「口径来自离线快照」标记。"""
    catalog = load_catalog()
    slot = DutySlot(
        ward_code="WARD01", day=dt.date(2026, 3, 2), staff_id="10023", staff_name="张伟",
        staff_level="高", is_workday=True, shift="白班", source_file="r.csv", source_line=2,
    )
    records = [
        ExecutionRecord(
            record_id="R-1", inpatient_no="IP-1", ward_code="WARD01", record_type="查房",
            occurred_at=dt.datetime(2026, 3, 2, 8, 30), staff_id="10023", staff_name="张伟",
            staff_title="主任医师", text="查房记录", source_file="f.csv", source_line=3,
        ),
        ExecutionRecord(
            record_id="R-2", inpatient_no="IP-1", ward_code="WARD01", record_type="查房",
            occurred_at=dt.datetime(2026, 3, 2, 15, 20), staff_id="10023", staff_name="张伟",
            staff_title="主任医师", text="查房记录", source_file="f.csv", source_line=4,
        ),
    ]
    calendar = EngineCalendar.load([2026], offline=True)
    assert calendar.source_for(dt.date(2026, 3, 2)) == "snapshot"
    assert calendar.label_for(dt.date(2026, 3, 2)) == OFFLINE_SNAPSHOT_LABEL
    result = run_records(records, [slot], catalog=catalog, calendar=calendar)
    r01 = [row for row in result.verdict_rows if row.clause_code == "CS-R01" and row.subject_type == "group"]
    assert r01
    for row in r01:
        assert row.operator_params.get("日历口径") == OFFLINE_SNAPSHOT_LABEL
        assert "cal-2026" in row.operator_params.get("规则集版本", "") or "cal-2026" in result.rule_set_version
    # 登记信息随批次落库（registration 含版本与来源）。
    reg = result.calendar_registration
    assert reg["registered"] is True
    assert reg["years"]["2026"]["source"] == "snapshot"


def test_calendar_years_collection():
    """批次日历年度 = 期间年度 ∪ 记录/排班/手术日期年度（跨年批次两个年度都要覆盖）。"""
    assert years_in_period("2026-03") == (2026,)
    assert years_in_period("bad") == ()
    slot = DutySlot(
        ward_code="WARD01", day=dt.date(2025, 12, 29), staff_id="10023", staff_name="张伟",
        staff_level="高", is_workday=True, shift="白班",
    )
    years = calendar_years_for("2026-01", slots=[slot])
    assert years == (2025, 2026)
