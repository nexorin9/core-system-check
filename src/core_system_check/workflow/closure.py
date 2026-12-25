# -*- coding: utf-8 -*-
"""整改回流闭环（任务 46 · M-G）：台账回流 → 「整改中」→「已闭环」+ 闭环计数。

写回不是终点（spec §8 输出闭环）：整改任务单回流后批次从「整改中」置
「已闭环」，闭环计数可回指任务单（``task_ref``）。

* :func:`rectify_flowback` —— 整改任务单回流：「已提交」→「整改中」
  （状态机驱动 + 审计留痕）。批次已在「整改中」时**新任务单回流只登记**
  （审计行），不改状态；其余状态拒发。
* :func:`close_flowback` —— 整改完成回流：「整改中」→「已闭环」；
  「已闭环」是终态，不同任务单再回流一律非法（已闭环不可再动）。
* **重复回流幂等**：同一 ``task_ref`` 回流两次只计一次——幂等检测走
  审计链（INSERT-only）：已有同 ``(批次, 操作类型, task_ref)`` 的审计行
  即跳过，不产生第二份计数、不写重复审计。
* **闭环计数落库**：计数以 ``close_flowback`` 审计行为真源（payload 含
  ``task_ref`` 回指任务单），:func:`closure_count` / :func:`closed_task_refs`
  按期间 / 规则集版本查询（批次主表与归档表都认——审计行不随归档消失）。

取舍说明：闭环计数**不写 rollups 载荷**——``compute_rollup`` 的载荷形态是
store 层契约（既有测试逐字段比对），把回流计数混进去会破坏其形状；审计表
只增不改，天然是「谁在何时闭环了哪张任务单」的可核查底稿。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Optional

from core_system_check.store.repo import (
    STATE_CLOSED,
    STATE_RECTIFYING,
    STATE_SUBMITTED,
)
from core_system_check.workflow.audit import (
    EVENT_CLOSE_FLOWBACK,
    EVENT_RECTIFY_FLOWBACK,
    AuditChain,
)
from core_system_check.workflow.errors import (
    E_STATE_TRANSITION_REJECTED,
    WorkflowError,
)
from core_system_check.workflow.states import (
    ACTION_CLOSE_FLOWBACK,
    ACTION_RECTIFY_FLOWBACK,
    BatchStateMachine,
)


@dataclass(frozen=True)
class FlowbackResult:
    """一次回流处理结果。``duplicate=True`` 表示同 task_ref 幂等跳过。"""

    batch_ref: str
    ok: bool
    state: str
    task_ref: str
    duplicate: bool = False
    detail: str = ""


def _require_task_ref(task_ref: str) -> str:
    text = str(task_ref or "").strip()
    if not text:
        raise ValueError("task_ref 不得为空（回流必须回指整改任务单）")
    return text


def rectify_flowback(
    conn,
    batch_ref: str,
    task_ref: str,
    *,
    actor: str = "台账回流",
    commit: bool = True,
) -> FlowbackResult:
    """整改任务单回流：「已提交」→「整改中」（状态机 + 审计留痕）。"""
    task_ref = _require_task_ref(task_ref)
    machine = BatchStateMachine(conn)
    audit = machine.audit_chain
    record = machine.record_of(batch_ref)
    # 幂等：同一 task_ref 已回流过 → 只计一次，不写重复审计。
    if audit.find(batch_ref=batch_ref, event_type=EVENT_RECTIFY_FLOWBACK, task_ref=task_ref):
        return FlowbackResult(
            batch_ref=batch_ref,
            ok=True,
            state=record.state,
            task_ref=task_ref,
            duplicate=True,
            detail="该整改任务单已回流过，幂等跳过（闭环计数不重复）",
        )
    if record.state == STATE_SUBMITTED:
        machine.advance(
            batch_ref,
            ACTION_RECTIFY_FLOWBACK,
            actor=actor,
            detail=f"整改任务单 {task_ref} 回流",
            commit=False,
        )
        # 回流事实落审计（payload 回指 task_ref；幂等检测与闭环计数都认它）。
        audit.record(
            EVENT_RECTIFY_FLOWBACK,
            {
                "task_ref": task_ref,
                "from_state": STATE_SUBMITTED,
                "to_state": STATE_RECTIFYING,
            },
            batch_ref=batch_ref,
            actor=actor,
        )
        state_after = machine.current_state(batch_ref)
    elif record.state == STATE_RECTIFYING:
        # 批次已在整改中：新任务单回流只登记审计，不改状态。
        audit.record(
            EVENT_RECTIFY_FLOWBACK,
            {
                "task_ref": task_ref,
                "state_at_flowback": record.state,
                "note": "批次已在整改中，本任务单仅登记",
            },
            batch_ref=batch_ref,
            actor=actor,
        )
        state_after = record.state
    else:
        raise WorkflowError(
            E_STATE_TRANSITION_REJECTED,
            f"整改回流只适用于「已提交」批次（或整改中登记），当前状态「{record.state}」",
        )
    if commit:
        conn.commit()
    return FlowbackResult(
        batch_ref=batch_ref, ok=True, state=state_after, task_ref=task_ref, duplicate=False
    )


def close_flowback(
    conn,
    batch_ref: str,
    task_ref: str,
    *,
    actor: str = "台账回流",
    commit: bool = True,
) -> FlowbackResult:
    """整改完成回流：「整改中」→「已闭环」；闭环计数落审计（回指 task_ref）。"""
    task_ref = _require_task_ref(task_ref)
    machine = BatchStateMachine(conn)
    audit = machine.audit_chain
    record = machine.record_of(batch_ref)
    if audit.find(batch_ref=batch_ref, event_type=EVENT_CLOSE_FLOWBACK, task_ref=task_ref):
        return FlowbackResult(
            batch_ref=batch_ref,
            ok=True,
            state=record.state,
            task_ref=task_ref,
            duplicate=True,
            detail="该任务单闭环回流已计过，幂等跳过",
        )
    if record.state != STATE_RECTIFYING:
        raise WorkflowError(
            E_STATE_TRANSITION_REJECTED,
            f"闭环回流只适用于「整改中」批次，当前状态「{record.state}」"
            + ("（已闭环是终态，不得再动）" if record.state == STATE_CLOSED else ""),
        )
    machine.advance(
        batch_ref,
        ACTION_CLOSE_FLOWBACK,
        actor=actor,
        detail=f"整改完成，任务单 {task_ref} 回流闭环",
        commit=False,
    )
    audit.record(
        EVENT_CLOSE_FLOWBACK,
        {
            "task_ref": task_ref,
            "from_state": STATE_RECTIFYING,
            "to_state": STATE_CLOSED,
        },
        batch_ref=batch_ref,
        actor=actor,
    )
    if commit:
        conn.commit()
    return FlowbackResult(
        batch_ref=batch_ref,
        ok=True,
        state=STATE_CLOSED,
        task_ref=task_ref,
        duplicate=False,
        detail="批次已闭环",
    )


# ---------------------------------------------------------------------------
# 闭环计数（审计链为真源；按期间 / 规则集版本过滤，主表 + 归档表都认）
# ---------------------------------------------------------------------------


def _batch_spanning(
    conn: sqlite3.Connection, batch_ref: str
) -> Optional[sqlite3.Row]:
    """批次行（主表查不到再查归档表——归档不破坏闭环计数的回指）。"""
    row = conn.execute(
        "SELECT ward_code, period, rule_set_version, state FROM batches WHERE batch_ref = ?",
        (batch_ref,),
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT ward_code, period, rule_set_version, state FROM batches_archive"
            " WHERE batch_ref = ?",
            (batch_ref,),
        ).fetchone()
    return row


def closed_task_refs(
    conn,
    period: Optional[str] = None,
    rule_set_version: Optional[str] = None,
) -> tuple[str, ...]:
    """闭环回流过的任务单回指清单（按期间 / 规则集版本过滤；去重保序）。"""
    refs: list[str] = []
    for record in AuditChain(conn).find(event_type=EVENT_CLOSE_FLOWBACK):
        if period is not None or rule_set_version is not None:
            batch = _batch_spanning(conn, record.batch_ref)
            if batch is None:
                continue
            if period is not None and str(batch["period"]) != period:
                continue
            if (
                rule_set_version is not None
                and str(batch["rule_set_version"]) != rule_set_version
            ):
                continue
        task_ref = str(record.payload.get("task_ref", ""))
        if task_ref and task_ref not in refs:
            refs.append(task_ref)
    return tuple(refs)


def closure_count(
    conn, period: Optional[str] = None, rule_set_version: Optional[str] = None
) -> int:
    """闭环计数：已闭环回流的整改任务单数（同一 task_ref 只计一次）。"""
    return len(closed_task_refs(conn, period, rule_set_version))


__all__ = [
    "FlowbackResult",
    "closure_count",
    "closed_task_refs",
    "close_flowback",
    "rectify_flowback",
]
