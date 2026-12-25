# -*- coding: utf-8 -*-
"""人工确认闸（任务 44 · M-G）：逐条确认与撤回 + 无确认拒写 + 快照失效。

确认闸是这个产品的伦理底线（spec §5「确认回写」、§9「人工责任边界」）：
模型结论、规则结论一律停在「待科室确认」，只有科主任逐条确认后才允许写回
生成整改任务单。**写回的前置检查在本模块服务端强制**——写回请求缺对应
确认记录直接拒（``E_WRITEBACK_UNCONFIRMED``，403 语义，附「该判定尚未
确认」说明），不靠调用方自觉。

确认记录三要素（落 ``confirmations`` 表 + 审计链）：

* ``confirmed_by`` 确认人（空确认人直接拒——确认必须落到人）；
* ``confirmed_at`` 确认时间；
* ``snapshot_hash`` 确认时点的判定行内容快照哈希
  （:func:`core_system_check.store.repo.verdict_snapshot_hash` 规范化序列化 sha256）。

**快照失效**：确认锁定的是「确认时点的内容」；后续判定行内容变化
（重跑 / 更正）使哈希对不上，旧确认自动失效，必须重新确认
（:func:`confirmation_state` 返回 ``"stale"`` → 写回闸抛
``E_CONFIRM_SNAPSHOT_STALE``）。

撤回（留审计）：

* :func:`withdraw_row` 逐条撤回——删除该自然键的当前确认，审计链落
  ``withdraw`` 事件（payload 含被撤确认的全部细节，事实不丢）；
* :func:`withdraw_batch` 批次级撤回——状态机 ``withdraw`` 动作把批次从
  「待科室确认」带回「待判定」（plan §5：确认人撤回留审计），同时撤掉
  该批次全部确认。

事务边界：每个入口在动作边界 ``commit``（确认记录 + 审计行同事务）；
批次级撤回用 ``commit=False`` 挂起状态机提交，由本模块统一提交。
"""

from __future__ import annotations

from typing import Optional, Sequence

from core_system_check.engine.verdicts import VerdictRow
from core_system_check.store.repo import (
    STATE_PENDING_CONFIRM,
    BatchRecord,
    ConfirmationRecord,
    ConfirmationRepository,
    VerdictRepository,
    verdict_snapshot_hash,
)
from core_system_check.workflow.audit import EVENT_CONFIRM, EVENT_WITHDRAW, AuditChain, verdict_payload
from core_system_check.workflow.errors import (
    E_CONFIRM_SNAPSHOT_STALE,
    E_CONFIRMATION_NOT_FOUND,
    E_STATE_TRANSITION_REJECTED,
    E_WRITEBACK_UNCONFIRMED,
    WorkflowError,
)
from core_system_check.workflow.states import ACTION_WITHDRAW, BatchStateMachine

#: 确认状态三取值：有效 / 缺确认 / 快照失效。
CONFIRM_VALID = "valid"
CONFIRM_MISSING = "missing"
CONFIRM_STALE = "stale"


def _day_text(row: VerdictRow) -> Optional[str]:
    return None if row.day is None else row.day.isoformat()


def _row_desc(row: VerdictRow) -> str:
    day = _day_text(row) or "未归日"
    return f"条款 {row.clause_code or '（拒判行）'} 病区 {row.ward_code} 医师 {row.staff_id} {day}"


def _require_pending_confirm(machine: BatchStateMachine, batch_ref: str) -> None:
    """确认 / 撤回只发生在「待科室确认」态。

    其他态（含已提交之后）做确认动作 → ``E_STATE_TRANSITION_REJECTED``：
    确认是推进状态的动作，状态不对就是非法动作，不默默接受。
    """
    record = machine.record_of(batch_ref)  # 批次不存在 → E_BATCH_NOT_FOUND
    if record.state != STATE_PENDING_CONFIRM:
        raise WorkflowError(
            E_STATE_TRANSITION_REJECTED,
            f"确认 / 撤回只适用于「待科室确认」批次，当前状态「{record.state}」",
        )


# ---------------------------------------------------------------------------
# 逐条确认
# ---------------------------------------------------------------------------


def confirm_row(
    conn,
    batch_ref: str,
    row: VerdictRow,
    confirmed_by: str,
    *,
    confirmed_at: Optional[str] = None,
    machine: Optional[BatchStateMachine] = None,
    audit: Optional[AuditChain] = None,
    commit: bool = True,
) -> ConfirmationRecord:
    """科主任逐条确认一条判定行：登记确认记录 + 落 ``confirm`` 审计行。

    确认记录含确认人、确认时间与确认时点的判定快照哈希。批次必须处于
    「待科室确认」态；确认动作本身不推进主状态（待科室确认→已提交 由
    「全部确认 + 写回成功」驱动，见 workflow/writeback.py）。
    """
    state_machine = machine or BatchStateMachine(conn, audit=audit)
    chain = audit or state_machine.audit_chain
    _require_pending_confirm(state_machine, batch_ref)
    record = ConfirmationRepository(conn).add(
        row, batch_ref, confirmed_by, confirmed_at
    )
    chain.record(
        EVENT_CONFIRM,
        verdict_payload(
            row,
            confirmed_by=record.confirmed_by,
            confirmed_at=record.confirmed_at,
            from_state=STATE_PENDING_CONFIRM,
            to_state=STATE_PENDING_CONFIRM,
            extra={
                "scope": "row",
                "confirmation_id": record.id,
                "snapshot_hash": record.snapshot_hash,
            },
        ),
        batch_ref=batch_ref,
        actor=record.confirmed_by,
    )
    if commit:
        conn.commit()
    return record


def withdraw_row(
    conn,
    batch_ref: str,
    row: VerdictRow,
    actor: str,
    *,
    machine: Optional[BatchStateMachine] = None,
    audit: Optional[AuditChain] = None,
    commit: bool = True,
) -> ConfirmationRecord:
    """逐条撤回：删除该自然键的当前确认，落 ``withdraw`` 审计行（留痕）。

    从未确认或已被撤回 → ``E_CONFIRMATION_NOT_FOUND``（不默默接受）。
    """
    state_machine = machine or BatchStateMachine(conn, audit=audit)
    chain = audit or state_machine.audit_chain
    _require_pending_confirm(state_machine, batch_ref)
    repo = ConfirmationRepository(conn)
    withdrawn = repo.withdraw(batch_ref, row.clause_code, row.ward_code, row.staff_id, _day_text(row))
    if withdrawn is None:
        raise WorkflowError(
            E_CONFIRMATION_NOT_FOUND,
            f"该判定没有可撤回的确认记录：{_row_desc(row)}",
        )
    chain.record(
        EVENT_WITHDRAW,
        verdict_payload(
            row,
            confirmed_by=withdrawn.confirmed_by,
            confirmed_at=withdrawn.confirmed_at,
            from_state=STATE_PENDING_CONFIRM,
            to_state=STATE_PENDING_CONFIRM,
            extra={
                "scope": "row",
                "confirmation_id": withdrawn.id,
                "snapshot_hash": withdrawn.snapshot_hash,
                "withdrawn_by": actor,
            },
        ),
        batch_ref=batch_ref,
        actor=actor,
    )
    if commit:
        conn.commit()
    return withdrawn


# ---------------------------------------------------------------------------
# 批次级撤回（状态机驱动：待科室确认 → 待判定，留审计）
# ---------------------------------------------------------------------------


def withdraw_batch(
    conn,
    batch_ref: str,
    actor: str,
    *,
    machine: Optional[BatchStateMachine] = None,
    audit: Optional[AuditChain] = None,
    commit: bool = True,
) -> BatchRecord:
    """确认人撤回整个批次：撤掉全部确认 + 状态机回到「待判定」。

    审计链完整留痕：每条被撤确认落一条 ``withdraw``（scope=batch），
    状态跃迁落一条 ``state_transition``（待科室确认 → 待判定）。
    返回撤回后的批次记录。
    """
    state_machine = machine or BatchStateMachine(conn, audit=audit)
    chain = audit or state_machine.audit_chain
    _require_pending_confirm(state_machine, batch_ref)
    repo = ConfirmationRepository(conn)
    withdrawn = repo.withdraw_all_for_batch(batch_ref)
    for record in withdrawn:
        chain.record(
            EVENT_WITHDRAW,
            {
                "scope": "batch",
                "confirmation_id": record.id,
                "clause_code": record.clause_code,
                "ward_code": record.ward_code,
                "staff_id": record.staff_id,
                "day": record.day,
                "snapshot_hash": record.snapshot_hash,
                "withdrawn_by": actor,
            },
            batch_ref=batch_ref,
            actor=actor,
        )
    state_machine.advance(
        batch_ref, ACTION_WITHDRAW, actor=actor, detail="确认人撤回，回到待判定", commit=False
    )
    if commit:
        conn.commit()
    return state_machine.record_of(batch_ref)


# ---------------------------------------------------------------------------
# 快照失效检测与写回前置检查（无确认拒写，403 语义）
# ---------------------------------------------------------------------------


def confirmation_state(conn, batch_ref: str, row: VerdictRow) -> str:
    """一条判定行的确认状态：``valid`` / ``missing`` / ``stale``。

    ``stale`` = 确认时点锁定的快照哈希与当前判定行内容不一致——判定变了，
    旧确认自动失效，必须重新确认。
    """
    record = ConfirmationRepository(conn).latest_natural(
        batch_ref, row.clause_code, row.ward_code, row.staff_id, _day_text(row)
    )
    if record is None:
        return CONFIRM_MISSING
    if record.snapshot_hash != verdict_snapshot_hash(row):
        return CONFIRM_STALE
    return CONFIRM_VALID


def require_confirmed(
    conn,
    batch_ref: str,
    rows: Optional[Sequence[VerdictRow]] = None,
) -> list[ConfirmationRecord]:
    """写回前置检查闸：批次内**每一条**判定行都必须有有效确认记录。

    * 缺确认 → :class:`WorkflowError` ``E_WRITEBACK_UNCONFIRMED``
      （403 语义，detail 附「该判定尚未确认」与具体行）；
    * 快照失效 → ``E_CONFIRM_SNAPSHOT_STALE``（判定内容已变，须重新确认）。

    ``rows`` 缺省读库内该批次全部判定行。返回批次当前有效确认记录列表
    （供组装写回 body 的 confirmed_by / confirmed_at）。
    """
    if rows is None:
        rows = VerdictRepository(conn).list_for_batch(batch_ref)
    repo = ConfirmationRepository(conn)
    found: list[ConfirmationRecord] = []
    seen: set[tuple] = set()
    for row in rows:
        key = (row.clause_code, row.ward_code, row.staff_id, _day_text(row))
        state = confirmation_state(conn, batch_ref, row)
        if state == CONFIRM_MISSING:
            raise WorkflowError(
                E_WRITEBACK_UNCONFIRMED,
                f"该判定尚未确认：{_row_desc(row)}（写回须经科主任逐条确认，确认闸拒发）",
            )
        if state == CONFIRM_STALE:
            raise WorkflowError(
                E_CONFIRM_SNAPSHOT_STALE,
                f"判定内容在确认后发生变化，旧确认失效须重新确认：{_row_desc(row)}",
            )
        if key not in seen:
            record = repo.latest_natural(batch_ref, *key[:3], key[3])
            if record is not None:
                found.append(record)
                seen.add(key)
    return found


def latest_confirmation(
    confirmations: Sequence[ConfirmationRecord],
) -> Optional[ConfirmationRecord]:
    """写回 body 的 confirmed_by / confirmed_at 取「最新一条确认」
    （confirmed_at 相同时取登记 id 更大者，结果可复现）。"""
    if not confirmations:
        return None
    return max(confirmations, key=lambda item: (item.confirmed_at, item.id))


__all__ = [
    "CONFIRM_MISSING",
    "CONFIRM_STALE",
    "CONFIRM_VALID",
    "confirm_row",
    "confirmation_state",
    "latest_confirmation",
    "require_confirmed",
    "withdraw_batch",
    "withdraw_row",
]
