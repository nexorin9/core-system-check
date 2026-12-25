"""任务 27：频次算子（CS-R01 / CS-R02）与算子框架的可复核断言。

覆盖：达标 / 不达标 / 不可判定三类；跨零点归自然日；调休上班日归工作日；
同日重复记录（同 record_id）合并计次；不同 record_id 正常计次；阈值缺失判
E_THRESHOLD_UNRESOLVED；无排班 E_ROSTER_MISSING；计划性表述 E_SEMANTIC_PENDING；
排班与日历冲突以排班为准并留痕；日历口径未登记（超出快照覆盖年份）待人工。
"""

from __future__ import annotations

import datetime as dt

import pytest

from core_system_check.adapters.base import DutySlot, ExecutionRecord
from core_system_check.clauses.catalog import Clause
from core_system_check.engine.calendar import EngineCalendar
from core_system_check.engine.operators import (
    NODE_ENTITY,
    NODE_INGEST,
    NODE_RULE,
    OPERATORS,
    OperatorContext,
    run_operator,
)
from core_system_check.engine.verdicts import (
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
)

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _clause(code: str = "CS-R01", threshold=2, workday: bool | None = True) -> Clause:
    return Clause(
        clause_code=code,
        basis_doc="domain/corpus/records/core_systems_18.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        clause_text="工作日每天至少查房2次" if code == "CS-R01" else "非工作日每天至少查房1次",
        operator="daily_frequency",
        threshold=threshold,
        workday=workday,
        fixability="manual",
        needs=("duty_roster", "is_workday"),
    )


def _record(
    record_id: str = "R-1",
    day: str = "2026-03-02",
    time: str = "08:30",
    staff_id: str = "10023",
    ward: str = "WARD01",
    rtype: str = "查房",
    needs_semantic: bool = False,
    line: int = 2,
) -> ExecutionRecord:
    occurred = dt.datetime.fromisoformat(f"{day} {time}")
    return ExecutionRecord(
        record_id=record_id,
        inpatient_no="IP-1",
        ward_code=ward,
        record_type=rtype,
        occurred_at=occurred,
        staff_id=staff_id,
        staff_name="张伟",
        staff_title="主任医师",
        text="查房：评估患者并记录生命体征。",
        source_file="round_export.csv",
        source_line=line,
        needs_semantic=needs_semantic,
        semantic_hint="拟明日" if needs_semantic else "",
    )


def _slot(day: str = "2026-03-02", staff_id: str = "10023", is_workday: bool = True, level: str = "高") -> DutySlot:
    return DutySlot(
        ward_code="WARD01",
        day=dt.date.fromisoformat(day),
        staff_id=staff_id,
        staff_name="张伟",
        staff_level=level,
        is_workday=is_workday,
        shift="白班",
        source_file="roster.csv",
        source_line=2,
    )


def _context(records, slots=(), calendar=None) -> OperatorContext:
    return OperatorContext(
        records=records,
        slots=slots,
        calendar=calendar,
        rule_set_version="v1-test",
        ward_code="WARD01",
        period="2026-03",
    )


@pytest.fixture(scope="module")
def calendar_2026() -> EngineCalendar:
    return EngineCalendar.load([2025, 2026], offline=True)


# ---------------------------------------------------------------------------
# 达标 / 不达标 / 不可判定三类
# ---------------------------------------------------------------------------


def test_pass_workday_two_rounds():
    """工作日 2 次查房 → 达标（阈值从条款目录取）。"""
    clause = _clause(threshold=2)
    results = run_operator(
        clause,
        _context(
            [_record("R-1", time="08:30"), _record("R-2", time="15:20")],
            [_slot()],
        ),
    )
    assert len(results) == 1
    row = results[0]
    assert row.verdict == VERDICT_PASS
    assert row.observed_count == 2
    assert row.threshold == 2
    assert row.reason_code == ""
    assert row.decision_path == (NODE_INGEST, NODE_ENTITY, NODE_RULE)
    assert row.operator_params["阈值"] == "2"


def test_fail_workday_one_round():
    """工作日仅 1 次 → 不达标 E_BELOW_THRESHOLD。"""
    results = run_operator(_clause(threshold=2), _context([_record("R-1")], [_slot()]))
    assert len(results) == 1
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_BELOW_THRESHOLD"
    assert results[0].observed_count == 1


def test_fail_slot_without_any_round_records_evidence_points_to_roster():
    """有排班但一条查房都没有 → 0 次不达标，证据行指向排班行。"""
    results = run_operator(_clause(threshold=2), _context([], [_slot()]))
    assert len(results) == 1
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].observed_count == 0
    evidence = results[0].evidence
    assert len(evidence) == 1
    assert evidence[0].source_file == "roster.csv"
    assert "当日无查房记录" in evidence[0].text


def test_nonworkday_clause_one_round_passes():
    """非工作日 1 次 → CS-R02 达标；工作日条款对非工作日不适用（不出行）。"""
    slot = _slot(is_workday=False)
    r02 = run_operator(_clause("CS-R02", threshold=1, workday=False), _context([_record()], [slot]))
    assert len(r02) == 1 and r02[0].verdict == VERDICT_PASS
    r01 = run_operator(_clause("CS-R01", threshold=2, workday=True), _context([_record()], [slot]))
    assert r01 == []  # 不适用 → 单列不计入达成率


def test_pending_no_roster_record():
    """无排班记录的日子不计入工作日基数 → 待人工 E_ROSTER_MISSING（不按周一到周五推断）。"""
    results = run_operator(_clause(threshold=2), _context([_record("R-1", day="2026-03-13")], []))
    assert len(results) == 1
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_ROSTER_MISSING"
    assert "排班" in results[0].operator_params["缺项"]


def test_pending_semantic_planned_expression():
    """计划性表述记录不计入次数，该组待人工 E_SEMANTIC_PENDING（现有行为保留）。"""
    records = [_record("R-1", needs_semantic=True), _record("R-2", time="15:00")]
    results = run_operator(_clause(threshold=2), _context(records, [_slot()]))
    assert len(results) == 1
    row = results[0]
    assert row.verdict == VERDICT_PENDING
    assert row.reason_code == "E_SEMANTIC_PENDING"
    assert row.observed_count == 1  # 已确认次数
    assert row.operator_params["待语义确认"] == "1"


def test_threshold_unresolved_when_catalog_missing():
    """阈值缺失（目录未登记）→ 不可判定 E_THRESHOLD_UNRESOLVED，不猜。"""
    results = run_operator(_clause(threshold=None), _context([_record("R-1"), _record("R-2")], [_slot()]))
    assert len(results) == 1
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_THRESHOLD_UNRESOLVED"


# ---------------------------------------------------------------------------
# 边界口径（写死且文档化）
# ---------------------------------------------------------------------------


def test_midnight_belongs_to_natural_day():
    """跨零点归自然日：23:50 与次日 00:10 分属两个日组，各自计次。"""
    records = [
        _record("R-1", day="2026-03-02", time="23:50"),
        _record("R-2", day="2026-03-03", time="00:10"),
    ]
    slots = [_slot(day="2026-03-02"), _slot(day="2026-03-03")]
    results = run_operator(_clause(threshold=2), _context(records, slots))
    assert len(results) == 2
    by_day = {row.day.isoformat(): row for row in results}
    assert set(by_day) == {"2026-03-02", "2026-03-03"}
    assert by_day["2026-03-02"].observed_count == 1
    assert by_day["2026-03-03"].observed_count == 1
    # 各日 1 次 < 2 → 都不达标（跨零点不合并、不串日）。
    assert all(row.verdict == VERDICT_FAIL for row in results)


def test_adjusted_workday_counts_as_workday(calendar_2026):
    """调休上班日（2026-02-14 周六补班）算工作日：排班 is_workday=True → CS-R01 适用。"""
    assert calendar_2026.is_workday(dt.date(2026, 2, 14)) is True
    slot = _slot(day="2026-02-14", is_workday=True)
    records = [_record("R-1", day="2026-02-14", time="08:30"), _record("R-2", day="2026-02-14", time="15:00")]
    results = run_operator(_clause(threshold=2, workday=True), _context(records, [slot], calendar_2026))
    assert len(results) == 1
    assert results[0].verdict == VERDICT_PASS
    # 非工作日条款不适用该日。
    r02 = run_operator(_clause("CS-R02", threshold=1, workday=False), _context(records, [slot], calendar_2026))
    assert r02 == []


def test_duplicate_record_id_merged_once():
    """同一查房事件的重复记录（同 record_id）合并为一次有效查房。"""
    records = [
        _record("R-1", time="08:30", line=2),
        _record("R-1", time="08:30", line=9),  # 重复投递：同编号
        _record("R-2", time="15:20", line=3),
    ]
    results = run_operator(_clause(threshold=2), _context(records, [_slot()]))
    assert len(results) == 1
    row = results[0]
    assert row.observed_count == 2  # 不是 3
    assert row.verdict == VERDICT_PASS
    assert row.operator_params["同编号重复合并"] == "1"


def test_different_record_ids_counted_separately():
    """不同 record_id 的不同查房正常计次（不把查房合成一次）。"""
    records = [
        _record("R-1", time="08:30", line=2),
        _record("R-2", time="09:00", line=3),
        _record("R-3", time="15:20", line=4),
    ]
    results = run_operator(_clause(threshold=2), _context(records, [_slot()]))
    assert results[0].observed_count == 3
    assert results[0].verdict == VERDICT_PASS


def test_calendar_conflict_slot_wins_with_trace(calendar_2026):
    """排班与日历冲突（周六补班：排班=工作日，日历=非工作日）→ 以排班为准并留痕。"""
    saturday = "2026-03-14"  # 普通周六：日历非工作日；医院排班标补班工作日
    assert calendar_2026.is_workday(dt.date(2026, 3, 14)) is False
    slot = _slot(day=saturday, is_workday=True)
    results = run_operator(
        _clause(threshold=2, workday=True),
        _context([_record("R-1", day=saturday)], [slot], calendar_2026),
    )
    assert len(results) == 1
    row = results[0]
    # 排班口径生效：适用工作日条款，1 次 < 2 → 不达标（若按日历推非工作日会误判达标）。
    assert row.verdict == VERDICT_FAIL
    assert "排班与日历冲突" in row.operator_params["日历核对"]
    assert "以排班槽位为准" in row.operator_params["日历核对"]


def test_calendar_unregistered_year_pending(calendar_2026):
    """超出快照覆盖年份（2027）→ 口径未登记 E_CALENDAR_UNREGISTERED 待人工，不按默认工作日。"""
    assert calendar_2026.is_workday(dt.date(2027, 1, 4)) is None
    day = "2027-01-04"
    slot = _slot(day=day, is_workday=True)
    results = run_operator(
        _clause(threshold=2, workday=True),
        _context([_record("R-1", day=day, time="08:30"), _record("R-2", day=day, time="15:00")], [slot], calendar_2026),
    )
    assert len(results) == 1
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_CALENDAR_UNREGISTERED"


def test_without_calendar_slot_is_sole_source():
    """未注入日历时排班是唯一口径来源（过渡兼容：不因缺日历而拒判）。"""
    results = run_operator(
        _clause(threshold=2),
        _context([_record("R-1"), _record("R-2", time="15:00")], [_slot()]),
    )
    assert results[0].verdict == VERDICT_PASS
    assert "日历核对" not in results[0].operator_params


# ---------------------------------------------------------------------------
# 算子框架：注册表与分发
# ---------------------------------------------------------------------------


def test_operator_registry_covers_seven_families():
    """框架支撑七个算子族（契约 OPERATOR_CONTRACT 同名）。"""
    from core_system_check.clauses.binding import SUPPORTED_OPERATORS

    assert set(OPERATORS) == set(SUPPORTED_OPERATORS)
    assert "semantic" in OPERATORS  # 语义算子只留接口，判定器由流水线注入


def test_run_operator_unregistered_raises():
    from core_system_check.errors import IngestError

    # 直接构造未注册算子的条款（绕过目录加载期的契约校验）。
    broken = Clause(
        clause_code="CS-R99",
        basis_doc="domain/corpus/records/core_systems_18.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        clause_text="占位条款",
        operator="no_such_operator",
        threshold=2,
        workday=True,
        fixability="manual",
        needs=(),
    )
    with pytest.raises(IngestError) as exc_info:
        run_operator(broken, _context([], []))
    assert exc_info.value.code == "E_OPERATOR_UNREGISTERED"
