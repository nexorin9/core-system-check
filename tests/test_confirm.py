# -*- coding: utf-8 -*-
"""任务 44 验收测试：人工确认闸（逐条确认与撤回 + 无确认拒写 + 快照失效）。

验收口径（task.json id 44 · proof）：

1. 确认后允许写回（确认记录在 → writeback 前置检查通过）；
2. 未确认被拒（403 语义 ``E_WRITEBACK_UNCONFIRMED``，附「该判定尚未确认」）；
3. 撤回后写回亦被拒；撤回留审计；
4. 判定变化使旧确认失效（``E_CONFIRM_SNAPSHOT_STALE``）须重新确认。

确认记录三要素逐条核对：confirmed_by（确认人落到人）、confirmed_at（确认
时间）、snapshot_hash（确认时点判定行内容快照哈希）。
"""

from __future__ import annotations

from datetime import date

import httpx
import pytest

from core_system_check.engine.verdicts import (
    VERDICT_FAIL,
    VERDICT_PASS,
    EvidenceRef,
    VerdictRow,
)
from core_system_check.store import (
    STATE_PENDING_CONFIRM,
    STATE_PENDING_JUDGE,
    STATE_SUBMITTED,
    BatchRepository,
    ConfirmationRepository,
    VerdictRepository,
    open_db,
    verdict_snapshot_hash,
)
from core_system_check.workflow import (
    ACTION_JUDGE_DONE,
    ACTION_RECTIFY_FLOWBACK,
    ACTION_SUBMIT,
    ACTION_WITHDRAW,
    CONFIRM_MISSING,
    CONFIRM_STALE,
    CONFIRM_VALID,
    EVENT_CONFIRM,
    EVENT_STATE_TRANSITION,
    EVENT_WITHDRAW,
    AuditChain,
    BatchStateMachine,
    E_CONFIRMATION_NOT_FOUND,
    E_CONFIRM_SNAPSHOT_STALE,
    E_STATE_TRANSITION_REJECTED,
    E_WRITEBACK_UNCONFIRMED,
    WorkflowError,
    confirm_row,
    confirmation_state,
    require_confirmed,
    writeback_batch,
    withdraw_batch,
    withdraw_row,
)


# ---------------------------------------------------------------------------
# 夹具与合成判定行
# ---------------------------------------------------------------------------


@pytest.fixture()
def conn(tmp_path):
    connection = open_db(tmp_path / "confirm.db")
    yield connection
    connection.close()


def make_row(clause_code, verdict, staff_id, day=date(2026, 3, 4)):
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
        reason_code="" if verdict == VERDICT_PASS else "E_BELOW_THRESHOLD",
        observed_count=2 if verdict == VERDICT_PASS else 0,
        threshold=2,
        fixability="auto",
        rule_set_version="v1",
        source_file="tests/samples/round_export.csv",
        evidence=(EvidenceRef("tests/samples/round_export.csv", 3, "查房记录", "RD1"),),
        operator_params={"观察次数": "2", "阈值": "2"},
        decision_path=("解析", "实体绑定", "规则"),
    )


def two_rows():
    return [
        make_row("CS-R01", VERDICT_PASS, "S1"),
        make_row("CS-R02", VERDICT_FAIL, "S2"),
    ]


@pytest.fixture()
def batch(conn):
    """一个「待科室确认」批次，带两条判定行（未确认）。"""
    record = BatchRepository(conn).get_or_create(
        "WARD01", "2026-03", "v1", state=STATE_PENDING_JUDGE
    )
    VerdictRepository(conn).replace_for_batch(record.batch_ref, two_rows())
    BatchStateMachine(conn).advance(record.batch_ref, ACTION_JUDGE_DONE)
    return BatchRepository(conn).get(record.batch_ref)


class RecordingClient:
    """写回客户端桩：记录请求；被调用即说明确认闸放行（测试据此断言拒发）。"""

    def __init__(self):
        self.requests = []

    def post(self, path, body, idempotency_key):
        self.requests.append({"path": path, "body": body, "key": idempotency_key})
        return httpx.Response(201, json={"accepted": True})

    @property
    def request_count(self):
        return len(self.requests)


# ---------------------------------------------------------------------------
# ① 逐条确认：记录三要素 + 审计 + 前置检查通过
# ---------------------------------------------------------------------------


def test_confirm_row_locks_actor_time_and_snapshot(conn, batch):
    rows = VerdictRepository(conn).list_for_batch(batch.batch_ref)
    record = confirm_row(conn, batch.batch_ref, rows[0], "张主任", confirmed_at="2026-03-31T10:00:00Z")

    # 确认记录三要素。
    assert record.confirmed_by == "张主任"
    assert record.confirmed_at == "2026-03-31T10:00:00Z"
    assert record.snapshot_hash == verdict_snapshot_hash(rows[0])
    stored = ConfirmationRepository(conn).latest_natural(
        batch.batch_ref, rows[0].clause_code, rows[0].ward_code, rows[0].staff_id,
        rows[0].day.isoformat(),
    )
    assert stored is not None and stored.snapshot_hash == record.snapshot_hash

    # 确认动作本身留审计（actor = 确认人）。
    confirms = AuditChain(conn).find(batch_ref=batch.batch_ref, event_type=EVENT_CONFIRM)
    assert len(confirms) == 1
    assert confirms[0].actor == "张主任"
    assert confirms[0].payload["scope"] == "row"
    assert confirms[0].payload["snapshot_hash"] == record.snapshot_hash
    assert confirms[0].payload["confirmed_by"] == "张主任"
    assert confirms[0].payload["confirmed_at"] == "2026-03-31T10:00:00Z"

    # 前置检查：该行确认有效。
    assert confirmation_state(conn, batch.batch_ref, rows[0]) == CONFIRM_VALID


def test_confirm_allows_writeback_gate_after_full_confirmation(conn, batch):
    rows = VerdictRepository(conn).list_for_batch(batch.batch_ref)
    for row in rows:
        confirm_row(conn, batch.batch_ref, row, "张主任")

    # 全部确认 → require_confirmed 通过并返回确认记录（写回 body 组装消费）。
    confirmations = require_confirmed(conn, batch.batch_ref, rows)
    assert len(confirmations) == 2

    # 写回前置检查通过 → 客户端被调用（真实台账形态在 test_writeback.py 核对）。
    client = RecordingClient()
    outcome = writeback_batch(conn, batch.batch_ref, client=client)
    assert outcome.ok is True
    assert client.request_count == 1
    # 确认且写回成功 → 已提交。
    assert BatchRepository(conn).get(batch.batch_ref).state == STATE_SUBMITTED


def test_confirm_empty_actor_rejected(conn, batch):
    rows = VerdictRepository(conn).list_for_batch(batch.batch_ref)
    with pytest.raises(ValueError):
        confirm_row(conn, batch.batch_ref, rows[0], "   ")


def test_confirm_requires_pending_confirm_state(conn, batch):
    rows = VerdictRepository(conn).list_for_batch(batch.batch_ref)
    # 已提交之后不得再确认（状态闸）。
    machine = BatchStateMachine(conn)
    for row in rows:
        confirm_row(conn, batch.batch_ref, row, "张主任")
    machine.advance(batch.batch_ref, ACTION_SUBMIT)
    machine.advance(batch.batch_ref, ACTION_RECTIFY_FLOWBACK)
    with pytest.raises(WorkflowError) as excinfo:
        confirm_row(conn, batch.batch_ref, rows[0], "张主任")
    assert excinfo.value.code == E_STATE_TRANSITION_REJECTED
    assert "待科室确认" in excinfo.value.detail


# ---------------------------------------------------------------------------
# ② 无确认拒写（403 语义，不靠调用方自觉）
# ---------------------------------------------------------------------------


def test_writeback_rejected_when_unconfirmed(conn, batch):
    client = RecordingClient()
    with pytest.raises(WorkflowError) as excinfo:
        writeback_batch(conn, batch.batch_ref, client=client)
    assert excinfo.value.code == E_WRITEBACK_UNCONFIRMED
    assert "该判定尚未确认" in excinfo.value.detail
    assert client.request_count == 0  # 拒发：一个请求都不发


def test_partial_confirmation_still_rejected(conn, batch):
    rows = VerdictRepository(conn).list_for_batch(batch.batch_ref)
    confirm_row(conn, batch.batch_ref, rows[0], "张主任")  # 只确认一条
    client = RecordingClient()
    with pytest.raises(WorkflowError) as excinfo:
        writeback_batch(conn, batch.batch_ref, client=client)
    # 闸按「全部判定行」要求：缺哪条拒哪条，不放行半批。
    assert excinfo.value.code == E_WRITEBACK_UNCONFIRMED
    assert "CS-R02" in excinfo.value.detail
    assert client.request_count == 0


# ---------------------------------------------------------------------------
# ③ 撤回：逐条撤回后写回亦被拒；批次级撤回回到待判定；均留审计
# ---------------------------------------------------------------------------


def test_withdraw_row_blocks_writeback_and_leaves_audit(conn, batch):
    rows = VerdictRepository(conn).list_for_batch(batch.batch_ref)
    for row in rows:
        confirm_row(conn, batch.batch_ref, row, "张主任")

    withdrawn = withdraw_row(conn, batch.batch_ref, rows[1], actor="张主任")
    assert withdrawn.confirmed_by == "张主任"
    assert withdrawn.snapshot_hash == verdict_snapshot_hash(rows[1])

    # 撤回后写回被拒（该行已无有效确认）。
    client = RecordingClient()
    with pytest.raises(WorkflowError) as excinfo:
        writeback_batch(conn, batch.batch_ref, client=client)
    assert excinfo.value.code == E_WRITEBACK_UNCONFIRMED
    assert client.request_count == 0

    # 审计链：confirm ×2 + withdraw ×1（撤回留痕，含被撤确认细节）。
    chain = AuditChain(conn).chain(batch.batch_ref)
    assert len([r for r in chain if r.event_type == EVENT_CONFIRM]) == 2
    withdrawals = [r for r in chain if r.event_type == EVENT_WITHDRAW]
    assert len(withdrawals) == 1
    assert withdrawals[0].payload["withdrawn_by"] == "张主任"
    assert withdrawals[0].payload["snapshot_hash"] == verdict_snapshot_hash(rows[1])

    # 重复撤回（已无确认）→ E_CONFIRMATION_NOT_FOUND，不默默接受。
    with pytest.raises(WorkflowError) as excinfo:
        withdraw_row(conn, batch.batch_ref, rows[1], actor="张主任")
    assert excinfo.value.code == E_CONFIRMATION_NOT_FOUND


def test_withdraw_batch_returns_to_pending_judge(conn, batch):
    rows = VerdictRepository(conn).list_for_batch(batch.batch_ref)
    for row in rows:
        confirm_row(conn, batch.batch_ref, row, "张主任")

    record = withdraw_batch(conn, batch.batch_ref, actor="张主任")
    assert record.state == STATE_PENDING_JUDGE
    assert ConfirmationRepository(conn).list_for_batch(batch.batch_ref) == []

    chain = AuditChain(conn).chain(batch.batch_ref)
    assert len([r for r in chain if r.event_type == EVENT_WITHDRAW]) == 2  # 逐条撤回留痕
    # 状态跃迁审计：夹具建批时有一条 judge_done，撤回本身再落一条（按动作过滤核对）。
    transitions = [
        r
        for r in chain
        if r.event_type == EVENT_STATE_TRANSITION
        and r.payload["action"] == ACTION_WITHDRAW
    ]
    assert len(transitions) == 1
    assert transitions[0].payload["from_state"] == STATE_PENDING_CONFIRM
    assert transitions[0].payload["to_state"] == STATE_PENDING_JUDGE

    # 撤回后写回被拒（状态已回到待判定，写回入口拒绝）。
    client = RecordingClient()
    with pytest.raises(WorkflowError) as excinfo:
        writeback_batch(conn, batch.batch_ref, client=client)
    assert excinfo.value.code == E_STATE_TRANSITION_REJECTED
    assert client.request_count == 0


def test_confirmation_natural_key_with_null_day(conn, batch):
    # 拒判行归不到日（day=None）：确认 / 失效检测 / 撤回走 NULL 安全自然键。
    no_day_row = make_row("CS-R09", VERDICT_FAIL, "S9", day=None)
    VerdictRepository(conn).replace_for_batch(
        batch.batch_ref, [no_day_row]
    )
    confirm_row(conn, batch.batch_ref, no_day_row, "张主任")
    assert confirmation_state(conn, batch.batch_ref, no_day_row) == CONFIRM_VALID
    withdraw_row(conn, batch.batch_ref, no_day_row, actor="张主任")
    assert confirmation_state(conn, batch.batch_ref, no_day_row) == CONFIRM_MISSING


# ---------------------------------------------------------------------------
# ④ 快照失效：判定变化使旧确认失效，须重新确认
# ---------------------------------------------------------------------------


def test_verdict_change_invalidates_confirmation(conn, batch):
    rows = VerdictRepository(conn).list_for_batch(batch.batch_ref)
    confirm_row(conn, batch.batch_ref, rows[0], "张主任")
    assert confirmation_state(conn, batch.batch_ref, rows[0]) == CONFIRM_VALID

    # 判定内容变化：CS-R01 结论从「达标」翻成「不达标」（重跑 / 更正形态）。
    changed = make_row("CS-R01", VERDICT_FAIL, "S1")
    VerdictRepository(conn).replace_for_batch(
        batch.batch_ref, [changed, rows[1]]
    )
    assert confirmation_state(conn, batch.batch_ref, changed) == CONFIRM_STALE

    # 失效确认阻断写回（E_CONFIRM_SNAPSHOT_STALE，须重新确认）。
    confirm_row(conn, batch.batch_ref, rows[1], "张主任")  # 另一条确认补齐
    client = RecordingClient()
    with pytest.raises(WorkflowError) as excinfo:
        writeback_batch(conn, batch.batch_ref, client=client)
    assert excinfo.value.code == E_CONFIRM_SNAPSHOT_STALE
    assert "重新确认" in excinfo.value.detail
    assert client.request_count == 0

    # 重新确认（锁定新快照）→ 失效解除，前置检查通过。
    confirm_row(conn, batch.batch_ref, changed, "张主任")
    assert confirmation_state(conn, batch.batch_ref, changed) == CONFIRM_VALID
    assert len(require_confirmed(conn, batch.batch_ref)) == 2


def test_unconfirmed_row_state_is_missing(conn, batch):
    rows = VerdictRepository(conn).list_for_batch(batch.batch_ref)
    assert confirmation_state(conn, batch.batch_ref, rows[0]) == CONFIRM_MISSING
