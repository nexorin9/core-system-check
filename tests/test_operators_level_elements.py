"""任务 29：级别算子（CS-R03 / CS-R04）＋ 要素三件套（CS-R12）＋
其余确定性算子（CS-R08 / CS-R10 / CS-R11 / CS-R13）的可复核断言。

级别算子覆盖：达标 / 不达标 / 级别缺失不可判定 / 自然周跨月 / 跨年周不重复计数。
要素算子覆盖：三要素齐全 / 缺其一 / 空白值（空串与纯空白等同缺失）。
R08 / R10 / R11 / R13 各覆盖达标 / 不达标 / 不可判定（含急诊豁免、无签名降级待人工）。
"""

from __future__ import annotations

import datetime as dt

import pytest

from core_system_check.adapters.base import DutySlot, ExecutionRecord, OperationEvent
from core_system_check.adapters.capability import ClauseDegradation, DegradationResult
from core_system_check.clauses.catalog import Clause
from core_system_check.engine.operators import (
    LEVEL_MAPPING,
    LEVEL_MAPPING_VERSION,
    OperatorContext,
    run_operator,
)
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
)


# ---------------------------------------------------------------------------
# 条款与数据夹具
# ---------------------------------------------------------------------------


def _weekly_clause(code: str, level: str, threshold: int) -> Clause:
    return Clause(
        clause_code=code,
        basis_doc="domain/corpus/records/core_systems_18.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        clause_text=f"{level}医师每周至少查房{threshold}次",
        operator="weekly_level_frequency",
        threshold=threshold,
        workday=None,
        fixability="manual",
        needs=("duty_roster", "staff_level", "is_workday"),
        level=level,
    )


R03 = _weekly_clause("CS-R03", "高级", 2)
R04 = _weekly_clause("CS-R04", "中级", 3)


def _slot(day: str, staff_id: str = "10031", level: str = "高", name: str = "陈磊", ward: str = "WARD02") -> DutySlot:
    return DutySlot(
        ward_code=ward,
        day=dt.date.fromisoformat(day),
        staff_id=staff_id,
        staff_name=name,
        staff_level=level,
        is_workday=True,
        shift="白班",
        source_file="roster.csv",
        source_line=2,
    )


def _round(record_id: str, day: str, time: str = "09:00", staff_id: str = "10031", ward: str = "WARD02") -> ExecutionRecord:
    return ExecutionRecord(
        record_id=record_id,
        inpatient_no="IP-1",
        ward_code=ward,
        record_type="查房",
        occurred_at=dt.datetime.fromisoformat(f"{day} {time}"),
        staff_id=staff_id,
        staff_name="陈磊",
        staff_title="主任医师",
        text="查房：评估患者并调整治疗方案。",
        source_file="round.csv",
        source_line=3,
    )


def _context(records=(), slots=(), **kw) -> OperatorContext:
    return OperatorContext(
        records=records,
        slots=slots,
        rule_set_version="v1-test",
        level_mapping_version=LEVEL_MAPPING_VERSION,
        ward_code="WARD02",
        period="2026-03",
        **kw,
    )


# ---------------------------------------------------------------------------
# 级别算子：达标 / 不达标
# ---------------------------------------------------------------------------


def test_level_mapping_covers_gold_values():
    """金标准 staff_level 实际取值为 高/中/低 —— 映射口径写死并留版本。"""
    assert LEVEL_MAPPING == {"高": "高级", "中": "中级", "低": "初级"}
    assert LEVEL_MAPPING_VERSION


def test_r03_pass_high_level_two_rounds_in_iso_week():
    """最高级别（高→高级）ISO 自然周内 2 次查房 → 达标（金标准 S2-004 同型）。"""
    slots = [_slot("2026-03-02"), _slot("2026-03-04")]
    records = [_round("R-1", "2026-03-02"), _round("R-2", "2026-03-04")]
    results = run_operator(R03, _context(records, slots))
    assert len(results) == 1
    row = results[0]
    assert row.verdict == VERDICT_PASS
    assert row.observed_count == 2
    assert row.operator_params["映射级别"] == "高级"
    assert row.operator_params["级别映射版本"] == LEVEL_MAPPING_VERSION
    # 周键：2026-03-02 所在 ISO 周（周一为 2026-03-02）。
    assert row.day == dt.date(2026, 3, 2)


def test_r03_fail_high_level_one_round():
    """最高级别当周仅 1 次 → 不达标（金标准 S2-013：不得与相邻周累加）。"""
    slots = [_slot("2026-03-16")]
    records = [_round("R-1", "2026-03-16")]
    results = run_operator(R03, _context(records, slots))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_BELOW_THRESHOLD"


def test_r04_pass_mid_level_three_rounds():
    """中间级别（中→中级）当周 3 次 → 达标（金标准 S2-006 同型）。"""
    slots = [_slot("2026-03-09", staff_id="10032", level="中", name="赵敏"),
             _slot("2026-03-10", staff_id="10032", level="中", name="赵敏"),
             _slot("2026-03-11", staff_id="10032", level="中", name="赵敏")]
    records = [
        _round("R-1", "2026-03-09", staff_id="10032"),
        _round("R-2", "2026-03-10", staff_id="10032"),
        _round("R-3", "2026-03-11", staff_id="10032"),
    ]
    results = run_operator(R04, _context(records, slots))
    assert len(results) == 1
    assert results[0].verdict == VERDICT_PASS
    assert results[0].observed_count == 3


def test_low_level_not_judged_by_r03_r04():
    """初级（低）医师不挂 CS-R03/R04 → 不出行（不适用单列）。"""
    slots = [_slot("2026-03-09", staff_id="10033", level="低", name="刘洋")]
    records = [_round("R-1", "2026-03-09", staff_id="10033")]
    assert run_operator(R03, _context(records, slots)) == []
    assert run_operator(R04, _context(records, slots)) == []


# ---------------------------------------------------------------------------
# 级别算子：不可判定（口径缺失 / 未登记，不按最低级别兜底）
# ---------------------------------------------------------------------------


def test_level_missing_unregistered_pending():
    """排班级别为空 → 不可判定 E_LEVEL_UNREGISTERED（金标准 S7-004：不按最低级别兜底）。"""
    slots = [_slot("2026-04-13", level="")]
    records = [_round("R-1", "2026-04-13")]
    results = run_operator(R03, _context(records, slots))
    assert len(results) == 1
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_LEVEL_UNREGISTERED"
    assert "不按最低级别兜底" in results[0].operator_params["缺项"]


def test_level_value_not_in_mapping_pending():
    """级别取值不在映射表（如「主任」）→ 不可判定「口径未登记」。"""
    slots = [_slot("2026-04-13", level="主任")]
    records = [_round("R-1", "2026-04-13")]
    results = run_operator(R03, _context(records, slots))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_LEVEL_UNREGISTERED"


# ---------------------------------------------------------------------------
# 级别算子：自然周口径（跨月正常归属 / 跨年周不重复计数）
# ---------------------------------------------------------------------------


def test_week_crossing_month_counts_once():
    """跨月周正常归属：2026-03-30（周一）～ 2026-04-05（周日）同一 ISO 周计一次。"""
    monday = dt.date(2026, 3, 30)
    sunday = dt.date(2026, 4, 5)
    assert monday.isocalendar()[:2] == sunday.isocalendar()[:2]  # 同一 ISO 周
    slots = [_slot("2026-03-30"), _slot("2026-04-02", level="高")]
    records = [_round("R-1", "2026-03-30"), _round("R-2", "2026-04-02")]
    results = run_operator(R03, _context(records, slots))
    assert len(results) == 1  # 只出一行（同一个自然周）
    assert results[0].observed_count == 2
    assert results[0].verdict == VERDICT_PASS


def test_cross_year_week_not_double_counted():
    """跨年周以 ISO 周为准、不得重复计数：2025-12-29 与 2026-01-02 同属 ISO 2026-W01。"""
    d1 = dt.date(2025, 12, 29)
    d2 = dt.date(2026, 1, 2)
    assert d1.isocalendar()[:2] == d2.isocalendar()[:2] == (2026, 1)
    slots = [_slot("2025-12-29"), _slot("2026-01-02")]
    records = [_round("R-1", "2025-12-29"), _round("R-2", "2026-01-02")]
    results = run_operator(R03, _context(records, slots))
    assert len(results) == 1  # 跨年周只计一次 → 2 次 ≥ 2 达标
    assert results[0].observed_count == 2
    assert results[0].verdict == VERDICT_PASS
    assert results[0].operator_params["ISO周"] == "2026-W01"


def test_year_boundary_weeks_are_separate():
    """2025-12-28（ISO 2025-W52）与 2025-12-29（ISO 2026-W01）是两个周，各计各的。"""
    assert dt.date(2025, 12, 28).isocalendar()[:2] == (2025, 52)
    assert dt.date(2025, 12, 29).isocalendar()[:2] == (2026, 1)
    slots = [_slot("2025-12-28"), _slot("2025-12-29")]
    records = [_round("R-1", "2025-12-28"), _round("R-2", "2025-12-29")]
    results = run_operator(R03, _context(records, slots))
    assert len(results) == 2  # 各周 1 次 < 2 → 两行都不达标（金标准 S7-005 同型）
    assert all(row.verdict == VERDICT_FAIL for row in results)


# ---------------------------------------------------------------------------
# 要素三件套（CS-R12）
# ---------------------------------------------------------------------------


def _critical(record_id: str = "R-12", **supplementary) -> ExecutionRecord:
    base = dict(
        record_id=record_id,
        inpatient_no="IP-1",
        ward_code="WARD01",
        record_type="危急值",
        occurred_at=dt.datetime(2026, 3, 12, 14, 5),
        staff_id="10025",
        staff_name="王强",
        staff_title="住院医师",
        text="危急值处置登记",
        source_file="critical.csv",
        source_line=4,
        handled_by="10025",
        handled_at=dt.datetime(2026, 3, 12, 14, 5),
        handle_note="已通知主管医师并完成对症处理。",
    )
    base.update(supplementary)
    return ExecutionRecord(**base)


R12 = Clause(
    clause_code="CS-R12",
    basis_doc="domain/corpus/records/core_systems_18.html",
    basis_no="国卫医发〔2018〕8号",
    basis_clause="十四、危急值报告制度（二）6",
    clause_text="确保危急值信息报告全流程的人员、时间、内容等关键要素可追溯",
    operator="element_completeness",
    threshold=["人员", "时间", "内容"],
    workday=None,
    fixability="auto",
    needs=(),
)


def test_r12_pass_three_elements_complete():
    """三要素齐全 → 达标（金标准 S5-003 同型）。"""
    results = run_operator(R12, _context([_critical()]))
    assert results[0].verdict == VERDICT_PASS


def test_r12_fail_one_element_missing():
    """缺「内容」一要素 → 不达标 E_ELEMENT_MISSING（金标准 S8-002）。"""
    rec = _critical(handle_note="")
    results = run_operator(R12, _context([rec]))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_ELEMENT_MISSING"
    assert results[0].operator_params["缺失要素"] == "内容"


def test_r12_fail_all_elements_report_only():
    """只登记未处置（三要素全空）→ 不达标（金标准 S5-009 的期望语义）。"""
    rec = _critical(handled_by="", handled_at=None, handle_note="")
    results = run_operator(R12, _context([rec]))
    assert results[0].verdict == VERDICT_FAIL
    assert set(results[0].operator_params["缺失要素"].split("、")) == {"人员", "时间", "内容"}


def test_r12_whitespace_equals_missing():
    """空串与纯空白等同缺失 → 不达标（金标准 S5-010：空白即缺失）。"""
    rec = _critical(handled_by="   ", handle_note="　")
    results = run_operator(R12, _context([rec]))
    assert results[0].verdict == VERDICT_FAIL
    assert "人员" in results[0].operator_params["缺失要素"]


def test_r12_pending_hour_precision():
    """处置时间只到小时 → 不可判定 E_MINUTE_PRECISION_MISSING（金标准 S5-012）。"""
    rec = _critical(handled_at=dt.datetime(2026, 3, 28, 14, 0), time_precision_flags={"handled_at": False})
    results = run_operator(R12, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_MINUTE_PRECISION_MISSING"


# ---------------------------------------------------------------------------
# 参与人计数（CS-R08）
# ---------------------------------------------------------------------------


def _discussion(record_id: str = "R-8", **supplementary) -> ExecutionRecord:
    base = dict(
        record_id=record_id,
        inpatient_no="IP-1",
        ward_code="WARD02",
        record_type="疑难病例讨论",
        occurred_at=dt.datetime(2026, 4, 2, 15, 0),
        staff_id="10031",
        staff_name="陈磊",
        staff_title="主任医师",
        text="疑难病例讨论",
        source_file="discuss.csv",
        source_line=5,
        participants=("10031", "10032"),
        participant_titles={"10031": "主任医师", "10032": "主治医师"},
    )
    base.update(supplementary)
    return ExecutionRecord(**base)


R08 = Clause(
    clause_code="CS-R08",
    basis_doc="domain/corpus/records/core_systems_18.html",
    basis_no="国卫医发〔2018〕8号",
    basis_clause="六、疑难病例讨论制度（二）4",
    clause_text="参加疑难病例讨论成员中应当至少有2人具有主治及以上专业技术职务任职资格",
    operator="participant_count",
    threshold=2,
    workday=None,
    fixability="manual",
    needs=(),
    min_title="主治医师及以上",
)


def test_r08_pass_two_qualified():
    """主治及以上 2 人 → 达标（金标准 S4-008）。"""
    results = run_operator(R08, _context([_discussion()]))
    assert results[0].verdict == VERDICT_PASS
    assert results[0].observed_count == 2


def test_r08_fail_only_one_qualified():
    """仅 1 人具备主治及以上（住院医师不计入）→ 不达标（金标准 S8-004）。"""
    rec = _discussion(
        participants=("10023", "10025"),
        participant_titles={"10023": "主任医师", "10025": "住院医师"},
    )
    results = run_operator(R08, _context([rec]))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_BELOW_THRESHOLD"
    assert results[0].observed_count == 1


def test_r08_pending_participants_missing():
    """参与人列表缺失/为空 → 不可判定（数据缺口）。"""
    rec = _discussion(participants=())
    results = run_operator(R08, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_PARTICIPANTS_MISSING"


def test_r08_pending_title_unregistered():
    """参与人职称未登记 → 不可判定（缺职称不硬算）。"""
    rec = _discussion(participant_titles={"10031": "主任医师"})
    results = run_operator(R08, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_VALUE_MISSING"
    assert "职称未登记" in results[0].operator_params["缺项"]


# ---------------------------------------------------------------------------
# 存在性算子（CS-R10 / CS-R11）
# ---------------------------------------------------------------------------


def _preop(record_id: str = "R-10", **supplementary) -> ExecutionRecord:
    base = dict(
        record_id=record_id,
        inpatient_no="IP-1",
        ward_code="WARD02",
        record_type="术前讨论",
        occurred_at=dt.datetime(2026, 3, 10, 14, 0),
        staff_id="10031",
        staff_name="陈磊",
        staff_title="主任医师",
        text="术前讨论：讨论手术指征与方式，形成结论。",
        source_file="preop.csv",
        source_line=6,
        participants=("10031",),
        participant_titles={"10031": "主任医师"},
        has_conclusion=True,
        in_chart=True,
        operation_no="OP-20260310-01",
    )
    base.update(supplementary)
    return ExecutionRecord(**base)


def _op(no: str = "OP-20260310-01", surgeon: str = "10031", emergency: bool = False) -> OperationEvent:
    return OperationEvent(
        operation_no=no,
        staff_id=surgeon,
        started_at=dt.datetime(2026, 3, 11, 9, 0),
        ended_at=dt.datetime(2026, 3, 11, 11, 30),
        is_emergency=emergency,
        source_file="his_operation",
        source_line=2,
    )


R10 = Clause(
    clause_code="CS-R10",
    basis_doc="domain/corpus/records/core_systems_18.html",
    basis_no="国卫医发〔2018〕8号",
    basis_clause="八、术前讨论制度（二）1",
    clause_text="除以紧急抢救生命为目的的急诊手术外，所有住院患者手术必须实施术前讨论，术者必须参加",
    operator="existence_check",
    threshold=None,
    workday=None,
    fixability="manual",
    needs=(),
    check_id="preop_discussion_present",
)

R11 = Clause(
    clause_code="CS-R11",
    basis_doc="domain/corpus/records/core_systems_18.html",
    basis_no="国卫医发〔2018〕8号",
    basis_clause="八、术前讨论制度（二）4",
    clause_text="术前讨论的结论应当记入病历",
    operator="existence_check",
    threshold=None,
    workday=None,
    fixability="auto",
    needs=(),
    check_id="preop_conclusion_recorded",
)


def test_r10_pass_non_emergency_with_surgeon_participating():
    """非急诊手术有术前讨论且术者参加 → 达标（金标准 S5-001）。"""
    results = run_operator(R10, _context([_preop()], operations=[_op()]))
    assert len(results) == 1
    assert results[0].verdict == VERDICT_PASS
    assert results[0].subject_id == "OP-20260310-01"


def test_r10_emergency_exempt_this_period():
    """急诊手术本期豁免（verdict=本期豁免，不计分子；金标准 S5-007）。"""
    results = run_operator(R10, _context([], operations=[_op(no="OP-EM", emergency=True)]))
    assert len(results) == 1
    assert results[0].verdict == VERDICT_EXEMPT
    assert "急诊" in results[0].operator_params["豁免依据"]


def test_r10_fail_surgeon_not_participated():
    """讨论存在但术者未参加 → 不达标 E_SURGEON_NOT_PARTICIPATED（金标准 S5-011）。"""
    rec = _preop(participants=("10032",), participant_titles={"10032": "主治医师"})
    results = run_operator(R10, _context([rec], operations=[_op(surgeon="10031")]))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_SURGEON_NOT_PARTICIPATED"


def test_r10_fail_no_discussion_record_for_operation():
    """数据源在（批内有术前讨论记录）但该台手术无对应讨论 → 不达标。"""
    other = _preop(record_id="R-OTHER", operation_no="OP-OTHER")
    results = run_operator(R10, _context([other], operations=[_op()]))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_PREOP_DISCUSSION_MISSING"


def test_r10_pending_source_entirely_missing_via_degradation():
    """术前讨论数据源整体缺失（能力降级清单）→ 不可判定 E_CAPABILITY_MISSING。"""
    degradation = DegradationResult(
        degraded=(ClauseDegradation(clause_code="CS-R10", missing=("preop_discussion",)),),
        undegraded=("CS-R01",),
    )
    results = run_operator(R10, _context([], operations=[_op()], degradation=degradation))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_CAPABILITY_MISSING"
    assert "数据源整体缺失" in results[0].operator_params["缺项"]


def test_r11_pass_conclusion_recorded():
    """结论段已记入病历且归档 → 达标（金标准 S5-002）。"""
    results = run_operator(R11, _context([_preop()]))
    assert results[0].verdict == VERDICT_PASS


def test_r11_fail_header_only():
    """只有表头无结论（has_conclusion=False ∧ in_chart=False）→ 不达标（金标准 S5-008）。"""
    rec = _preop(has_conclusion=False, in_chart=False)
    results = run_operator(R11, _context([rec]))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_ELEMENT_MISSING"


def test_r11_pending_fields_not_delivered():
    """结论段/归档标记未交付（None）→ 不可判定 E_VALUE_MISSING（缺字段不猜）。"""
    rec = _preop(has_conclusion=None, in_chart=None)
    results = run_operator(R11, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_VALUE_MISSING"


# ---------------------------------------------------------------------------
# 审核签字要素（CS-R13）
# ---------------------------------------------------------------------------


def _rescue(record_id: str = "R-13", **supplementary) -> ExecutionRecord:
    base = dict(
        record_id=record_id,
        inpatient_no="IP-1",
        ward_code="WARD01",
        record_type="抢救",
        occurred_at=dt.datetime(2026, 4, 3, 9, 25),
        staff_id="10024",
        staff_name="李静",
        staff_title="主治医师",
        text="抢救记录已入病历，主持人已审核并签字。",
        source_file="rescue.csv",
        source_line=7,
        host_staff_id="10024",
        signed_by="10024",
    )
    base.update(supplementary)
    return ExecutionRecord(**base)


R13 = Clause(
    clause_code="CS-R13",
    basis_doc="domain/corpus/records/core_systems_18.html",
    basis_no="国卫医发〔2018〕8号",
    basis_clause="七、急危重患者抢救制度（二）4",
    clause_text="主持抢救的人员应当审核并签字",
    operator="element_completeness",
    threshold=["电子签名", "签署人一致"],
    workday=None,
    fixability="auto",
    needs=(),
)


def test_r13_pass_signature_matches_host():
    """电子签名存在且签署人 == 主持人 → 达标（金标准 S4-007）。"""
    results = run_operator(R13, _context([_rescue()]))
    assert results[0].verdict == VERDICT_PASS


def test_r13_fail_signature_mismatch():
    """签名人与主持人不一致 → 不达标 E_SIGNATURE_MISMATCH（金标准 S4-013）。"""
    rec = _rescue(signed_by="10023", host_staff_id="10024")
    results = run_operator(R13, _context([rec]))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_SIGNATURE_MISMATCH"


def test_r13_pending_no_signature_degrades_to_manual():
    """无电子签名 → 降级待人工 E_SIGNATURE_MISSING（spec §4 口径）。"""
    rec = _rescue(signed_by="")
    results = run_operator(R13, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_SIGNATURE_MISSING"
    assert "降级待人工" in results[0].operator_params["缺项"]


def test_r13_pending_host_unregistered():
    """主持人未登记 → 无法核对一致性 → 不可判定 E_VALUE_MISSING。"""
    rec = _rescue(host_staff_id="")
    results = run_operator(R13, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_VALUE_MISSING"
