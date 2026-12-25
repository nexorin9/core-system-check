# -*- coding: utf-8 -*-
"""任务 43 验收测试：批次状态机（6 态显式转移表 + 非法跃迁报错 + 标记位并存）。

验收口径（task.json id 43 · proof）：

1. 合法路径逐条可走（待取数→待判定→待科室确认→已提交→整改中→已闭环），
   含撤回路径（待科室确认→待判定，留审计）；
2. 六类非法跃迁各被拒且带错误码（E_STATE_TRANSITION_REJECTED），不默默接受；
3. 「部分失败」「降级批」「待写回」标记位与主状态并存且互不覆盖
   （三标记位同时置位断言）；
4. ``semantics/degrade.py`` 的 ``apply_degraded_patch`` 契约与真实批次库
   的适配核对（store 桩须有 writeback_calls / batch_status）。
"""

from __future__ import annotations

from datetime import date

import pytest

from core_system_check.engine.verdicts import VERDICT_PASS, EvidenceRef, VerdictRow
from core_system_check.semantics.degrade import (
    HELD_BATCH_STATUS,
    apply_degraded_patch,
    build_degraded_batch_patch,
)
from core_system_check.store import (
    BATCH_STATES,
    STATE_CLOSED,
    STATE_PENDING_CONFIRM,
    STATE_PENDING_FETCH,
    STATE_PENDING_JUDGE,
    STATE_RECTIFYING,
    STATE_SUBMITTED,
    BatchRepository,
    open_db,
)
from core_system_check.workflow import (
    ACTIONS,
    ACTION_CLOSE_FLOWBACK,
    ACTION_FETCH_DONE,
    ACTION_JUDGE_DONE,
    ACTION_RECTIFY_FLOWBACK,
    ACTION_SUBMIT,
    ACTION_WITHDRAW,
    EVENT_STATE_TRANSITION,
    TERMINAL_STATES,
    TRANSITION_TABLE,
    VERDICT_FROZEN_STATES,
    AuditChain,
    BatchStateMachine,
    DegradedStoreBridge,
    E_BATCH_NOT_FOUND,
    E_STATE_TRANSITION_REJECTED,
    WorkflowError,
    allowed_actions,
    next_state,
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def conn(tmp_path):
    connection = open_db(tmp_path / "states.db")
    yield connection
    connection.close()


def make_batch(conn, ward="WARD01", period="2026-03", version="v1", state=STATE_PENDING_FETCH):
    return BatchRepository(conn).get_or_create(ward, period, version, state=state)


def make_row(clause_code="CS-R01", verdict=VERDICT_PASS, staff_id="S1", day=date(2026, 3, 4)):
    return VerdictRow(
        clause_code=clause_code,
        basis_doc="医疗质量安全核心制度要点",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        basis_text="工作日查房至少 2 次。",
        ward_code="WARD01",
        staff_id=staff_id,
        staff_name="合成",
        day=day,
        is_workday=True,
        verdict=verdict,
        reason_code="",
        observed_count=2,
        threshold=2,
        fixability="auto",
        rule_set_version="v1",
        source_file="tests/samples/round_export.csv",
        evidence=(EvidenceRef("tests/samples/round_export.csv", 3, "查房记录", "RD1"),),
        operator_params={"观察次数": "2", "阈值": "2"},
        decision_path=("解析", "实体绑定", "规则"),
    )


# ---------------------------------------------------------------------------
# 转移表自身：闭集 + 与存储层 6 态常量对齐
# ---------------------------------------------------------------------------


def test_transition_table_is_closed_and_aligned_with_store_states():
    # 转移表里的每个状态都是存储层登记的 6 态之一（不另起一套状态）。
    for action, table in TRANSITION_TABLE.items():
        assert action in ACTIONS
        for current, target in table.items():
            assert current in BATCH_STATES
            assert target in BATCH_STATES
    # 已闭环是终态：没有任何出边（「已闭环」不出现在任何转移表的当前态键里）。
    assert TERMINAL_STATES == frozenset({STATE_CLOSED})
    assert all(STATE_CLOSED not in table for table in TRANSITION_TABLE.values())
    # 每个非终态都至少有一个出边动作。
    for state in BATCH_STATES:
        if state != STATE_CLOSED:
            assert allowed_actions(state), f"状态 {state} 没有任何合法动作"


# ---------------------------------------------------------------------------
# ① 合法路径逐条可走（含撤回）
# ---------------------------------------------------------------------------


def test_legal_path_every_step_walkable_with_audit(conn):
    batch = make_batch(conn)
    machine = BatchStateMachine(conn)
    ref = batch.batch_ref

    assert machine.current_state(ref) == STATE_PENDING_FETCH
    machine.advance(ref, ACTION_FETCH_DONE, actor="取数流水线")
    assert machine.current_state(ref) == STATE_PENDING_JUDGE
    machine.advance(ref, ACTION_JUDGE_DONE, actor="判定内核")
    assert machine.current_state(ref) == STATE_PENDING_CONFIRM
    machine.advance(ref, ACTION_SUBMIT, actor="质控台账写回")
    assert machine.current_state(ref) == STATE_SUBMITTED
    machine.advance(ref, ACTION_RECTIFY_FLOWBACK, actor="台账回流")
    assert machine.current_state(ref) == STATE_RECTIFYING
    machine.advance(ref, ACTION_CLOSE_FLOWBACK, actor="台账回流")
    assert machine.current_state(ref) == STATE_CLOSED

    # 状态跃迁写审计：五次合法跃迁五条 state_transition，按时间序可读出前后状态。
    chain = AuditChain(conn).chain(ref)
    transitions = [row for row in chain if row.event_type == EVENT_STATE_TRANSITION]
    assert len(transitions) == 5
    assert [row.payload["from_state"] for row in transitions] == [
        STATE_PENDING_FETCH,
        STATE_PENDING_JUDGE,
        STATE_PENDING_CONFIRM,
        STATE_SUBMITTED,
        STATE_RECTIFYING,
    ]
    assert [row.payload["to_state"] for row in transitions] == [
        STATE_PENDING_JUDGE,
        STATE_PENDING_CONFIRM,
        STATE_SUBMITTED,
        STATE_RECTIFYING,
        STATE_CLOSED,
    ]
    assert [row.payload["action"] for row in transitions] == [
        ACTION_FETCH_DONE,
        ACTION_JUDGE_DONE,
        ACTION_SUBMIT,
        ACTION_RECTIFY_FLOWBACK,
        ACTION_CLOSE_FLOWBACK,
    ]


def test_withdraw_path_returns_to_pending_judge_with_audit(conn):
    batch = make_batch(conn, state=STATE_PENDING_CONFIRM)
    machine = BatchStateMachine(conn)
    ref = batch.batch_ref

    updated = machine.advance(ref, ACTION_WITHDRAW, actor="张主任", detail="确认人撤回")
    assert updated.state == STATE_PENDING_JUDGE
    assert machine.current_state(ref) == STATE_PENDING_JUDGE

    transitions = [
        row
        for row in AuditChain(conn).chain(ref)
        if row.event_type == EVENT_STATE_TRANSITION
    ]
    assert len(transitions) == 1
    assert transitions[0].payload["from_state"] == STATE_PENDING_CONFIRM
    assert transitions[0].payload["to_state"] == STATE_PENDING_JUDGE
    assert transitions[0].payload["action"] == ACTION_WITHDRAW
    assert transitions[0].actor == "张主任"


def test_can_advance_preflight_matches_table(conn):
    batch = make_batch(conn, state=STATE_PENDING_CONFIRM)
    machine = BatchStateMachine(conn)
    ref = batch.batch_ref
    assert machine.can_advance(ref, ACTION_WITHDRAW) is True
    assert machine.can_advance(ref, ACTION_SUBMIT) is True
    assert machine.can_advance(ref, ACTION_FETCH_DONE) is False
    assert machine.can_advance("不存在的批次", ACTION_FETCH_DONE) is False
    assert next_state(ACTION_WITHDRAW, STATE_PENDING_CONFIRM) == STATE_PENDING_JUDGE
    assert next_state(ACTION_WITHDRAW, STATE_SUBMITTED) is None


# ---------------------------------------------------------------------------
# ② 六类非法跃迁各被拒且带错误码（不默默接受）
# ---------------------------------------------------------------------------

#: (初始状态, 动作, 类别说明) —— 越级推进 / 已提交后改结论 / 已闭环再撤回 / 回退 / 未知动作。
ILLEGAL_TRANSITION_CASES = [
    (STATE_PENDING_JUDGE, ACTION_SUBMIT, "越级推进：待判定→已提交（跳过待科室确认）"),
    (STATE_PENDING_FETCH, ACTION_JUDGE_DONE, "越级推进：待取数→待科室确认"),
    (STATE_SUBMITTED, ACTION_WITHDRAW, "已提交后再改结论：提交后撤回回退"),
    (STATE_CLOSED, ACTION_WITHDRAW, "已闭环再撤回（终态无出边）"),
    (STATE_RECTIFYING, ACTION_SUBMIT, "整改中回退已提交（倒退）"),
    (STATE_PENDING_JUDGE, "teleport", "未知动作"),
]


@pytest.mark.parametrize("state,action,description", ILLEGAL_TRANSITION_CASES)
def test_illegal_transitions_rejected_with_error_code(conn, state, action, description):
    batch = make_batch(conn, ward="WARD01", state=state)
    machine = BatchStateMachine(conn)
    ref = batch.batch_ref

    with pytest.raises(WorkflowError) as excinfo:
        machine.advance(ref, action)
    assert excinfo.value.code == E_STATE_TRANSITION_REJECTED
    # 非法跃迁被拒后：状态原样不动、不落任何跃迁审计（不默默接受）。
    assert machine.current_state(ref) == state
    assert AuditChain(conn).chain(ref) == []


def test_advance_missing_batch_raises_batch_not_found(conn):
    machine = BatchStateMachine(conn)
    with pytest.raises(WorkflowError) as excinfo:
        machine.advance("不存在的batch_ref", ACTION_FETCH_DONE)
    assert excinfo.value.code == E_BATCH_NOT_FOUND


def test_verdicts_frozen_after_submit(conn):
    batch = make_batch(conn, state=STATE_PENDING_JUDGE)
    machine = BatchStateMachine(conn)
    ref = batch.batch_ref
    assert machine.verdicts_frozen(ref) is False
    machine.advance(ref, ACTION_JUDGE_DONE)
    assert machine.verdicts_frozen(ref) is False
    machine.advance(ref, ACTION_SUBMIT)
    assert machine.verdicts_frozen(ref) is True  # 已提交：结论属于台账事实
    machine.advance(ref, ACTION_RECTIFY_FLOWBACK)
    assert machine.verdicts_frozen(ref) is True
    machine.advance(ref, ACTION_CLOSE_FLOWBACK)
    assert machine.verdicts_frozen(ref) is True
    assert VERDICT_FROZEN_STATES == frozenset(
        {STATE_SUBMITTED, STATE_RECTIFYING, STATE_CLOSED}
    )


# ---------------------------------------------------------------------------
# ③ 标记位与主状态并存且互不覆盖
# ---------------------------------------------------------------------------


def test_three_flags_coexist_with_state_without_overwriting(conn):
    batch = make_batch(conn, state=STATE_PENDING_CONFIRM)
    machine = BatchStateMachine(conn)
    ref = batch.batch_ref

    # 部分失败 + 降级批 + 待写回同时置位。
    machine.set_flags(ref, partial_failure=True, degraded=True, pending_writeback=True)
    record = BatchRepository(conn).get(ref)
    assert record.state == STATE_PENDING_CONFIRM  # 主状态分毫不动
    assert record.partial_failure is True
    assert record.degraded is True
    assert record.pending_writeback is True

    # DB 层逐列核对：标记位是 batches 表的独立列，与 state 列并存。
    row = conn.execute(
        "SELECT state, partial_failure, degraded, pending_writeback FROM batches WHERE batch_ref = ?",
        (ref,),
    ).fetchone()
    assert row["state"] == STATE_PENDING_CONFIRM
    assert (row["partial_failure"], row["degraded"], row["pending_writeback"]) == (1, 1, 1)

    # 清一个标记位不动其余（None = 不动）。
    machine.set_flags(ref, degraded=False)
    record = BatchRepository(conn).get(ref)
    assert record.degraded is False
    assert record.partial_failure is True
    assert record.pending_writeback is True
    assert record.state == STATE_PENDING_CONFIRM

    # 标记位不影响转移表合法性判断（写回入口的降级拦截在 writeback，不在状态机）。
    assert next_state(ACTION_SUBMIT, record.state) == STATE_SUBMITTED


def test_hold_for_writeback_keeps_state_and_sets_flag(conn):
    batch = make_batch(conn, state=STATE_PENDING_CONFIRM)
    machine = BatchStateMachine(conn)
    ref = batch.batch_ref

    record = machine.hold_for_writeback(ref, actor="写回队列")
    assert record.state == STATE_PENDING_CONFIRM  # 写回失败 → 状态保持
    assert record.pending_writeback is True

    # 非「待科室确认」态挂起待写回 → 拒绝。
    machine.set_flags(ref, pending_writeback=False)
    machine.advance(ref, ACTION_SUBMIT)
    with pytest.raises(WorkflowError) as excinfo:
        machine.hold_for_writeback(ref)
    assert excinfo.value.code == E_STATE_TRANSITION_REJECTED


# ---------------------------------------------------------------------------
# ④ apply_degraded_patch 契约适配核对（semantics 桩属性 ↔ 真实批次库）
# ---------------------------------------------------------------------------


def test_degraded_patch_contract_via_bridge(conn):
    batch = make_batch(conn, state=STATE_PENDING_CONFIRM)
    ref = batch.batch_ref
    bridge = DegradedStoreBridge(conn, ref)

    # 契约前置：writeback_calls 恒 0、batch_status 是「待科室确认」。
    assert bridge.writeback_calls == 0
    assert bridge.batch_status == HELD_BATCH_STATUS == STATE_PENDING_CONFIRM

    patch = build_degraded_batch_patch(degraded_reason="E_MODEL_UNREACHABLE")
    apply_degraded_patch(bridge, patch)

    # semantics 侧契约：不触发写回、不推进状态（越过「待科室确认」即抛）。
    assert bridge.writeback_calls == 0
    assert bridge.batch_status == STATE_PENDING_CONFIRM
    assert bridge.degraded is True
    assert bridge.degraded_reason == "E_MODEL_UNREACHABLE"
    assert list(patch.affected_clauses)

    # 标记位落库：与主状态并存（degraded=1，state 不变）。
    bridge.persist()
    record = BatchRepository(conn).get(ref)
    assert record.degraded is True
    assert record.state == STATE_PENDING_CONFIRM
    row = conn.execute(
        "SELECT state, degraded FROM batches WHERE batch_ref = ?", (ref,)
    ).fetchone()
    assert row["degraded"] == 1


def test_degraded_patch_rejected_on_advanced_batch(conn):
    # 已越过「待科室确认」的批次不得再打降级补丁（契约由 semantics 侧强制）。
    batch = make_batch(conn, ward="WARD02", state=STATE_PENDING_JUDGE)
    bridge = DegradedStoreBridge(conn, batch.batch_ref)
    patch = build_degraded_batch_patch(degraded_reason="E_MODEL_UNREACHABLE")
    with pytest.raises(RuntimeError):
        apply_degraded_patch(bridge, patch)


def test_workflow_does_not_import_reporting_or_engine_statistics():
    # 依赖纪律：workflow 包不 import reporting/ 与 engine.statistics
    # （整改草稿 / 汇总载荷经注入回调消费，并行代理实现）。
    import pathlib
    import re

    workflow_dir = (
        pathlib.Path(__file__).resolve().parents[1]
        / "src"
        / "core_system_check"
        / "workflow"
    )
    for source in sorted(workflow_dir.glob("*.py")):
        text = source.read_text(encoding="utf-8")
        assert not re.search(r"(from|import)\s+core_system_check\.reporting\b", text), source.name
        assert not re.search(r"(from|import)\s+core_system_check\.engine\.statistics\b", text), source.name
