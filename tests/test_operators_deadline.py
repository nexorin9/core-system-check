"""任务 28：时限算子（CS-R05 / CS-R06 / CS-R07 / CS-R09）的可复核断言。

覆盖：四条条款各达标 / 不达标 / 不可判定；**恰好等于阈值判达标**（制度口径
「24 小时内」含 24h、「10 分钟到位」含 10min）；缺分钟精度、缺到场时刻、术者身份
不明三类缺口各有断言，reason_code 与缺项说明可核对；负时间差（时间序异常）待人工。
"""

from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from core_system_check.adapters.base import ExecutionRecord, OperationEvent
from core_system_check.clauses.catalog import Clause
from core_system_check.engine.operators import OperatorContext, run_operator
from core_system_check.engine.verdicts import (
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
)


def _deadline_clause(code: str, deadline_id: str, amount: int, unit: str, needs=()) -> Clause:
    return Clause(
        clause_code=code,
        basis_doc="domain/corpus/records/core_systems_18.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="三、会诊制度（二）2",
        clause_text="时限条款",
        operator="deadline",
        threshold={"amount": amount, "unit": unit},
        workday=None,
        fixability="manual",
        needs=needs,
        deadline_id=deadline_id,
    )


R06 = _deadline_clause("CS-R06", "emergency_consult", 10, "minute", needs=("minute_precision",))
R07 = _deadline_clause("CS-R07", "routine_consult", 24, "hour")
R09 = _deadline_clause("CS-R09", "rescue_chart", 6, "hour", needs=("minute_precision",))
R05 = _deadline_clause("CS-R05", "postop_round", 24, "hour", needs=("operation_event",))


def _record(rtype: str = "会诊", record_id: str = "R-1", day: str = "2026-03-02", **supplementary) -> ExecutionRecord:
    occurred = dt.datetime.fromisoformat(f"{day} 10:00")
    base = dict(
        record_id=record_id,
        inpatient_no="IP-1",
        ward_code="WARD01",
        record_type=rtype,
        occurred_at=occurred,
        staff_id="10032",
        staff_name="赵敏",
        staff_title="主治医师",
        text=f"{rtype}记录",
        source_file="consult.csv",
        source_line=2,
    )
    base.update(supplementary)
    return ExecutionRecord(**base)


def _context(records=(), operations=(), known=(), bound=()) -> OperatorContext:
    return OperatorContext(
        records=records,
        operations=operations,
        known_staff_ids=frozenset(known),
        bound_staff_ids=frozenset(bound),
        rule_set_version="v1-test",
        ward_code="WARD02",
        period="2026-03",
    )


# ---------------------------------------------------------------------------
# CS-R06 急会诊 10 分钟到位
# ---------------------------------------------------------------------------


def test_r06_pass_within_threshold():
    """请求 10:00、到位 10:08（8 分钟 ≤ 10）→ 达标。"""
    rec = _record(is_urgent=True, requested_at=dt.datetime(2026, 3, 2, 10, 0), arrived_at=dt.datetime(2026, 3, 2, 10, 8))
    results = run_operator(R06, _context([rec]))
    assert len(results) == 1
    assert results[0].verdict == VERDICT_PASS
    assert results[0].operator_params["实际用时"] == "8分钟"


def test_r06_boundary_exactly_threshold_passes():
    """恰好 10 分钟到位 → 按制度口径（「10 分钟内」含 10min）判达标。"""
    rec = _record(is_urgent=True, requested_at=dt.datetime(2026, 3, 2, 10, 0), arrived_at=dt.datetime(2026, 3, 2, 10, 10))
    results = run_operator(R06, _context([rec]))
    assert results[0].verdict == VERDICT_PASS


def test_r06_fail_over_threshold():
    """13 分钟 > 10 → 不达标 E_DEADLINE_EXCEEDED。"""
    rec = _record(is_urgent=True, requested_at=dt.datetime(2026, 3, 2, 10, 0), arrived_at=dt.datetime(2026, 3, 2, 10, 13))
    results = run_operator(R06, _context([rec]))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_DEADLINE_EXCEEDED"


def test_r06_pending_missing_arrival_time():
    """缺到场时刻 → 不可判定，缺项说明可核对（金标准 S4-015 同型）。"""
    rec = _record(is_urgent=True, requested_at=dt.datetime(2026, 3, 2, 10, 0), arrived_at=None)
    results = run_operator(R06, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_TIME_FIELD_MISSING"
    assert "到位时刻" in results[0].operator_params["缺项"]


def test_r06_pending_missing_requested_time():
    """缺请求发出时刻 → 不可判定（不得拿开单时间顶替）。"""
    rec = _record(is_urgent=True, requested_at=None, arrived_at=dt.datetime(2026, 3, 2, 10, 8))
    results = run_operator(R06, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_TIME_FIELD_MISSING"
    assert "请求发出时刻" in results[0].operator_params["缺项"]


def test_r06_pending_negative_delta():
    """到位早于请求发出（负时间差）→ 不可判定 E_NEGATIVE_TIME_DELTA（时间序异常）。"""
    rec = _record(
        is_urgent=True,
        requested_at=dt.datetime(2026, 3, 2, 10, 30),
        arrived_at=dt.datetime(2026, 3, 2, 10, 0),
    )
    results = run_operator(R06, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_NEGATIVE_TIME_DELTA"


def test_r06_pending_missing_minute_precision():
    """到位时刻只到小时 → 不可判定 E_MINUTE_PRECISION_MISSING（10 分钟口径算不出）。"""
    rec = _record(
        is_urgent=True,
        requested_at=dt.datetime(2026, 3, 2, 10, 0),
        arrived_at=dt.datetime(2026, 3, 2, 10, 0),
        time_precision_flags={"arrived_at": False},
    )
    results = run_operator(R06, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_MINUTE_PRECISION_MISSING"


def test_r06_request_form_rejected():
    """会诊申请单不是会诊执行 → 拒判待人工 E_RECORD_TYPE_REJECTED（金标准 S4-016）。"""
    rec = _record(rtype="会诊申请单", is_urgent=True)
    results = run_operator(R06, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_RECORD_TYPE_REJECTED"
    assert "申请" in results[0].operator_params["缺项"]


# ---------------------------------------------------------------------------
# CS-R07 普通会诊 24 小时完成
# ---------------------------------------------------------------------------


def test_r07_pass_and_boundary():
    """11 小时 ≤ 24h 达标；恰好 24h 按制度口径（含 24h）达标。"""
    rec = _record(is_urgent=False, requested_at=dt.datetime(2026, 3, 3, 9, 0), completed_at=dt.datetime(2026, 3, 3, 20, 0))
    assert run_operator(R07, _context([rec]))[0].verdict == VERDICT_PASS
    rec_boundary = _record(
        is_urgent=False,
        requested_at=dt.datetime(2026, 3, 2, 10, 0),
        completed_at=dt.datetime(2026, 3, 3, 10, 0),
    )
    assert run_operator(R07, _context([rec_boundary]))[0].verdict == VERDICT_PASS


def test_r07_fail_over_threshold():
    """26 小时 > 24h → 不达标。"""
    rec = _record(is_urgent=False, requested_at=dt.datetime(2026, 3, 2, 10, 0), completed_at=dt.datetime(2026, 3, 3, 12, 0))
    results = run_operator(R07, _context([rec]))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_DEADLINE_EXCEEDED"


def test_r07_pending_missing_completed_time():
    """缺完成时刻 → 不可判定（金标准 S8-003：不得拿记录创建时间当完成时间）。"""
    rec = _record(is_urgent=False, requested_at=dt.datetime(2026, 3, 2, 10, 0), completed_at=None)
    results = run_operator(R07, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_TIME_FIELD_MISSING"
    assert "完成时刻" in results[0].operator_params["缺项"]


# ---------------------------------------------------------------------------
# CS-R09 抢救记录 6 小时入病历且精确到分钟
# ---------------------------------------------------------------------------


def _rescue(**supplementary) -> ExecutionRecord:
    base = dict(
        rtype="抢救",
        record_id="R-9",
        day="2026-03-04",
        rescue_ended_at=dt.datetime(2026, 3, 4, 10, 20),
        charted_at=dt.datetime(2026, 3, 4, 15, 40),
        host_staff_id="10023",
        signed_by="10023",
    )
    base.update(supplementary)
    return _record(**base)


def test_r09_pass_with_precision_and_signature():
    """5 小时 20 分 ≤ 6h ∧ 分钟精度 ∧ 签名存在 → 达标（金标准 S4-005）。"""
    results = run_operator(R09, _context([_rescue()]))
    assert results[0].verdict == VERDICT_PASS
    assert results[0].operator_params["实际用时"] == "5小时20分钟"


def test_r09_boundary_exactly_6_hours_passes():
    """恰好 6 小时 → 按制度口径判达标。"""
    rec = _rescue(charted_at=dt.datetime(2026, 3, 4, 16, 20))
    assert run_operator(R09, _context([rec]))[0].verdict == VERDICT_PASS


def test_r09_fail_over_threshold():
    """8 小时 30 分 > 6h → 不达标（金标准 S4-012）。"""
    rec = _rescue(charted_at=dt.datetime(2026, 3, 4, 18, 50))
    results = run_operator(R09, _context([rec]))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_DEADLINE_EXCEEDED"


def test_r09_pending_missing_rescue_end_time():
    """缺抢救结束时间 → 不可判定，说明缺哪项（金标准 S7-009）。"""
    rec = _rescue(rescue_ended_at=None)
    results = run_operator(R09, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_TIME_FIELD_MISSING"
    assert "抢救结束时间" in results[0].operator_params["缺项"]


def test_r09_pending_missing_minute_precision():
    """抢救结束时间只写到小时 → 不可判定 E_MINUTE_PRECISION_MISSING（金标准 S4-011）。"""
    rec = _rescue(
        rescue_ended_at=dt.datetime(2026, 3, 4, 10, 0),
        time_precision_flags={"rescue_ended_at": False},
    )
    results = run_operator(R09, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_MINUTE_PRECISION_MISSING"
    assert "分钟" in results[0].operator_params["缺项"]


def test_r09_pending_missing_signature():
    """签名栏空白 → 不可判定 E_SIGNATURE_MISSING（金标准 S4-014：不能直接判不达标）。"""
    rec = _rescue(signed_by="")
    results = run_operator(R09, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_SIGNATURE_MISSING"
    assert "签名" in results[0].operator_params["缺项"]


def test_r09_cross_midnight_same_rescue():
    """跨零点按同一场抢救计算时限，不按自然日拆（金标准 S4-006）。"""
    rec = _rescue(
        day="2026-03-06",
        rescue_started_at=dt.datetime(2026, 3, 5, 22, 10),
        rescue_ended_at=dt.datetime(2026, 3, 5, 22, 55),
        charted_at=dt.datetime(2026, 3, 6, 3, 50),
    )
    results = run_operator(R09, _context([rec]))
    assert results[0].verdict == VERDICT_PASS
    assert results[0].operator_params["实际用时"] == "4小时55分钟"


# ---------------------------------------------------------------------------
# CS-R05 术者术后 24 小时内亲自查房
# ---------------------------------------------------------------------------


def _operation(no: str = "OP-1", surgeon: str = "10031", ended: str = "2026-04-17 09:30", emergency: bool = False) -> OperationEvent:
    started = dt.datetime(2026, 4, 17, 8, 0)
    end_value = dt.datetime.fromisoformat(ended)
    return OperationEvent(
        operation_no=no,
        staff_id=surgeon,
        started_at=started,
        ended_at=end_value,
        is_emergency=emergency,
        source_file="his_operation",
        source_line=3,
    )


def test_r05_pass_surgeon_rounds_within_24h():
    """术者本人 4 小时后查房 → 达标。"""
    op = _operation()
    rec = _record(rtype="查房", record_id="R-5", staff_id="10031", day="2026-04-17")
    rec = dataclasses.replace(rec, occurred_at=dt.datetime(2026, 4, 17, 13, 30))
    results = run_operator(R05, _context([rec], [op], known={"10031"}, bound={"10031"}))
    assert results[0].verdict == VERDICT_PASS
    assert results[0].subject_id == "OP-1"


def test_r05_fail_round_outside_window():
    """术者 25 小时后才查房 → 不达标 E_SURGEON_ROUND_NOT_FOUND（金标准 S7-007）。"""
    op = _operation()
    rec = _record(rtype="查房", record_id="R-6", staff_id="10031", day="2026-04-18")
    rec = dataclasses.replace(rec, occurred_at=dt.datetime(2026, 4, 18, 10, 30))
    results = run_operator(R05, _context([rec], [op], known={"10031"}, bound={"10031"}))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_SURGEON_ROUND_NOT_FOUND"
    # 证据回指：迟到查房记录也在证据里（可核对「实际发生了什么」）。
    assert any(ev.record_id == "R-6" for ev in results[0].evidence)


def test_r05_fail_round_by_non_surgeon():
    """窗口内查房是别人做的（术者未亲自）→ 不达标（金标准 S7-008）。"""
    op = _operation()
    rec = _record(rtype="查房", record_id="R-7", staff_id="10032", day="2026-04-17")
    rec = dataclasses.replace(rec, occurred_at=dt.datetime(2026, 4, 17, 14, 0))
    results = run_operator(R05, _context([rec], [op], known={"10031", "10032"}, bound={"10032"}))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_SURGEON_ROUND_NOT_FOUND"


def test_r05_pending_surgeon_unbound():
    """术者身份未绑定 → 不可判定 E_ENTITY_UNBOUND 并说明缺项。"""
    op = _operation(surgeon="99999")
    results = run_operator(R05, _context([], [op], known={"10031"}, bound={"10031"}))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_ENTITY_UNBOUND"
    assert "术者身份未绑定" in results[0].operator_params["缺项"]


def test_r05_pending_round_identity_unbound():
    """窗口内查房记录身份未绑定 → 不可判定（无法确认是否术者本人）。"""
    op = _operation()
    rec = _record(rtype="查房", record_id="R-8", staff_id="88888", day="2026-04-17")
    rec = dataclasses.replace(rec, occurred_at=dt.datetime(2026, 4, 17, 12, 0))
    results = run_operator(R05, _context([rec], [op], known={"10031"}, bound={"10031"}))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_ENTITY_UNBOUND"


def test_r05_no_round_at_all_fails():
    """术后 24h 内无任何查房 → 不达标（每台非急诊手术都要有对应查房）。"""
    op = _operation()
    results = run_operator(R05, _context([], [op], known={"10031"}, bound={"10031"}))
    assert results[0].verdict == VERDICT_FAIL
    assert results[0].reason_code == "E_SURGEON_ROUND_NOT_FOUND"
    assert "窗口内无任何查房记录" in results[0].operator_params["缺项说明"]


def test_deadline_threshold_unresolved():
    """目录阈值形态非法 → 不可判定 E_THRESHOLD_UNRESOLVED，不猜。"""
    clause = _deadline_clause("CS-R06", "emergency_consult", 10, "fortnight")
    rec = _record(is_urgent=True, requested_at=dt.datetime(2026, 3, 2, 10, 0), arrived_at=dt.datetime(2026, 3, 2, 10, 8))
    results = run_operator(clause, _context([rec]))
    assert results[0].verdict == VERDICT_PENDING
    assert results[0].reason_code == "E_THRESHOLD_UNRESOLVED"
