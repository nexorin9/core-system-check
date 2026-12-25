# -*- coding: utf-8 -*-
"""批次状态机（任务 43 · M-G）：6 态显式转移表 + 非法跃迁报错 + 标记位并存。

批次状态是本产品在院内的真实业务坐标（spec §5「业务状态生命周期」，
plan §5 状态机图）：

    待取数 ──取数成功──> 待判定 ──判定完成──> 待科室确认 ──确认且写回成功──> 已提交
                                            │                    │
                                            │                    └──写回失败──> 待科室确认（pending_writeback 置位）
                                            └──确认人撤回（留审计）──> 待判定
    已提交 ──整改任务单回流──> 整改中 ──整改完成回流──> 已闭环

三条纪律（与 store 层分工，见 ``store/repo.py`` 模块头）：

1. **状态只能由明确动作推进**：转移表是闭集（:data:`TRANSITION_TABLE`），
   越级推进（待判定→已提交）、已提交后再改结论（withdraw / judge_done 回退）、
   已闭环再撤回等一律抛 :class:`~core_system_check.workflow.errors.WorkflowError`
   （错误码 ``E_STATE_TRANSITION_REJECTED``），**不默默接受**。存储层的
   ``BatchRepository.set_state`` 只写库不校验，校验集中在本模块。
2. **「部分失败」「降级批」「待写回」是与主状态并存的标记位，不是独立状态**：
   置标记不改主状态（``set_flags`` 直通 ``BatchRepository.set_flags``），
   三个标记位互不覆盖、可与任意主状态并存。降级批的「不推进不写回」由
   确认闸 / 写回入口拦截（``workflow/writeback.py`` 对 ``degraded`` 批次拒发），
   不在转移表里另开口子。
3. **状态跃迁写审计**：每次合法跃迁落一条 ``state_transition`` 审计行
   （payload 含前后状态与动作）；审计链只增不改（``workflow/audit.py``）。

撤回路径：确认人可撤回回到「待判定」（动作 ``withdraw``，仅「待科室确认」
态可用），撤回本身留审计——逐条撤回在 ``workflow/confirm.py``，批次级撤回
走本状态机。

事务边界：:meth:`BatchStateMachine.advance` 默认在动作边界 ``commit``
（状态 UPDATE + 审计 INSERT 同事务）；组合动作（批次级撤回）以
``commit=False`` 挂起，由调用方统一提交。
"""

from __future__ import annotations

from typing import Mapping, Optional

from core_system_check.store.repo import (
    STATE_CLOSED,
    STATE_PENDING_CONFIRM,
    STATE_PENDING_FETCH,
    STATE_PENDING_JUDGE,
    STATE_RECTIFYING,
    STATE_SUBMITTED,
    BatchRecord,
    BatchRepository,
)
from core_system_check.workflow.audit import EVENT_STATE_TRANSITION, AuditChain
from core_system_check.workflow.errors import (
    E_BATCH_NOT_FOUND,
    E_STATE_TRANSITION_REJECTED,
    WorkflowError,
)

# ---------------------------------------------------------------------------
# 动作与显式转移表（闭集）
# ---------------------------------------------------------------------------

#: 取数成功：待取数 → 待判定
ACTION_FETCH_DONE = "fetch_done"
#: 判定完成：待判定 → 待科室确认
ACTION_JUDGE_DONE = "judge_done"
#: 确认且写回成功：待科室确认 → 已提交（确认闸在 workflow/confirm.py 与 writeback.py）
ACTION_SUBMIT = "submit"
#: 确认人撤回：待科室确认 → 待判定（留审计）
ACTION_WITHDRAW = "withdraw"
#: 整改任务单回流：已提交 → 整改中
ACTION_RECTIFY_FLOWBACK = "rectify_flowback"
#: 整改完成回流：整改中 → 已闭环
ACTION_CLOSE_FLOWBACK = "close_flowback"

#: 全部动作（审计 payload 与文档引用）。
ACTIONS: tuple[str, ...] = (
    ACTION_FETCH_DONE,
    ACTION_JUDGE_DONE,
    ACTION_SUBMIT,
    ACTION_WITHDRAW,
    ACTION_RECTIFY_FLOWBACK,
    ACTION_CLOSE_FLOWBACK,
)

#: 显式转移表：``{动作: {当前状态: 目标状态}}``。不在表内的 (状态, 动作) 一律拒绝。
TRANSITION_TABLE: Mapping[str, Mapping[str, str]] = {
    ACTION_FETCH_DONE: {STATE_PENDING_FETCH: STATE_PENDING_JUDGE},
    ACTION_JUDGE_DONE: {STATE_PENDING_JUDGE: STATE_PENDING_CONFIRM},
    ACTION_SUBMIT: {STATE_PENDING_CONFIRM: STATE_SUBMITTED},
    ACTION_WITHDRAW: {STATE_PENDING_CONFIRM: STATE_PENDING_JUDGE},
    ACTION_RECTIFY_FLOWBACK: {STATE_SUBMITTED: STATE_RECTIFYING},
    ACTION_CLOSE_FLOWBACK: {STATE_RECTIFYING: STATE_CLOSED},
}

#: 「已闭环」是终态：没有任何出边（已闭环再撤回等一律非法）。
TERMINAL_STATES: frozenset[str] = frozenset({STATE_CLOSED})

#: 判定行冻结状态：提交之后的结论属于台账事实，本地不得再改判定内容
#: （「已提交后再改结论」非法；重跑须走口径版本变化 → 新批次）。
VERDICT_FROZEN_STATES: frozenset[str] = frozenset(
    {STATE_SUBMITTED, STATE_RECTIFYING, STATE_CLOSED}
)


def allowed_actions(state: str) -> tuple[str, ...]:
    """一个状态下合法的动作清单（错误提示与界面按钮态消费）。"""
    return tuple(action for action in ACTIONS if state in TRANSITION_TABLE[action])


def next_state(action: str, current: str) -> Optional[str]:
    """动作在当前状态下的目标状态；非法跃迁返回 None（不抛，供预检）。"""
    return TRANSITION_TABLE.get(action, {}).get(current)


# ---------------------------------------------------------------------------
# BatchStateMachine
# ---------------------------------------------------------------------------


class BatchStateMachine:
    """批次状态机：校验转移表、落库、写审计。

    参数 ``audit`` 缺省时按 ``conn`` 自建 :class:`AuditChain`；注入共享实例
    可让调用方把多个动作挂进同一个显式事务。
    """

    def __init__(self, conn, audit: Optional[AuditChain] = None) -> None:
        self._conn = conn
        self._repo = BatchRepository(conn)
        self._audit = audit if audit is not None else AuditChain(conn)

    @property
    def audit_chain(self) -> AuditChain:
        """本状态机使用的审计链（确认 / 写回模块组合动作时共享同一实例）。"""
        return self._audit

    # --- 读取 -----------------------------------------------------------------

    def current_state(self, batch_ref: str) -> str:
        record = self._repo.get(batch_ref)
        if record is None:
            raise WorkflowError(E_BATCH_NOT_FOUND, f"batch_ref={batch_ref}")
        return record.state

    def record_of(self, batch_ref: str) -> BatchRecord:
        record = self._repo.get(batch_ref)
        if record is None:
            raise WorkflowError(E_BATCH_NOT_FOUND, f"batch_ref={batch_ref}")
        return record

    def can_advance(self, batch_ref: str, action: str) -> bool:
        record = self._repo.get(batch_ref)
        if record is None:
            return False
        return next_state(action, record.state) is not None

    def verdicts_frozen(self, batch_ref: str) -> bool:
        """判定内容是否已冻结（已提交 / 整改中 / 已闭环）。"""
        return self.current_state(batch_ref) in VERDICT_FROZEN_STATES

    # --- 推进 -----------------------------------------------------------------

    def advance(
        self,
        batch_ref: str,
        action: str,
        *,
        actor: str = "system",
        detail: str = "",
        commit: bool = True,
    ) -> BatchRecord:
        """按动作推进一个批次的状态；非法跃迁抛 :class:`WorkflowError`。

        每次合法跃迁落一条 ``state_transition`` 审计行（payload 含前后状态、
        动作与说明）。``commit=True`` 时状态与审计在同一事务提交。
        """
        if action not in ACTIONS:
            raise WorkflowError(
                E_STATE_TRANSITION_REJECTED,
                f"未知动作 {action!r}；合法动作：{list(ACTIONS)}",
            )
        record = self.record_of(batch_ref)  # 批次不存在 → E_BATCH_NOT_FOUND
        target = next_state(action, record.state)
        if target is None:
            raise WorkflowError(
                E_STATE_TRANSITION_REJECTED,
                f"批次 {batch_ref} 当前状态「{record.state}」不允许动作「{action}」"
                f"（该状态下合法动作：{list(allowed_actions(record.state))}）",
            )
        updated = self._repo.set_state(batch_ref, target)
        self._audit.record(
            EVENT_STATE_TRANSITION,
            {
                "from_state": record.state,
                "to_state": target,
                "action": action,
                "detail": detail,
            },
            batch_ref=batch_ref,
            actor=actor,
        )
        if commit:
            self._conn.commit()
        return updated

    def hold_for_writeback(self, batch_ref: str, *, actor: str = "system") -> BatchRecord:
        """写回失败后的挂起：主状态**保持「待科室确认」不变**，只置
        ``pending_writeback`` 标记位（plan §5：写回失败 → 待科室确认 + 置位）。

        标记位与主状态并存，互不覆盖；不产生状态跃迁，故不写 state_transition
        审计行（写回失败自身的审计由 ``workflow/writeback.py`` 落）。
        """
        record = self.record_of(batch_ref)
        if record.state != STATE_PENDING_CONFIRM:
            raise WorkflowError(
                E_STATE_TRANSITION_REJECTED,
                f"待写回挂起只适用于「待科室确认」批次，当前状态「{record.state}」",
            )
        return self.set_flags(batch_ref, pending_writeback=True, actor=actor)

    # --- 标记位（与主状态并存，不是状态） --------------------------------------

    def set_flags(
        self,
        batch_ref: str,
        *,
        partial_failure: Optional[bool] = None,
        degraded: Optional[bool] = None,
        pending_writeback: Optional[bool] = None,
        actor: str = "system",
        commit: bool = True,
    ) -> BatchRecord:
        """置标记位（None = 不动）。直通存储层，**不改主状态**。"""
        record = self.record_of(batch_ref)
        updated = self._repo.set_flags(
            batch_ref,
            partial_failure=partial_failure,
            degraded=degraded,
            pending_writeback=pending_writeback,
        )
        if commit:
            self._conn.commit()
        return updated


# ---------------------------------------------------------------------------
# 降级批契约适配（semantics/degrade.py 的 apply_degraded_patch 消费）
# ---------------------------------------------------------------------------


class DegradedStoreBridge:
    """``apply_degraded_patch(store, patch)`` 契约与真实批次库的适配桥。

    semantics 侧的降级补丁只认两个桩属性：``store.writeback_calls``（必须
    恒为 0——降级批不触发写回）与 ``store.batch_status``（必须仍是
    「待科室确认」——不得越过）。本桥把这两个属性接到真实
    :class:`BatchRepository` 上，并把 ``apply_degraded_patch`` 置上的
    ``degraded`` / ``degraded_reason`` / ``affected_clauses`` 经 :meth:`persist`
    落回 ``batches`` 表的标记位列（与主状态并存）。

    用法::

        patch = build_degraded_batch_patch(degraded_reason="E_MODEL_UNREACHABLE")
        bridge = DegradedStoreBridge(conn, batch_ref)
        apply_degraded_patch(bridge, patch)   # 契约校验在 semantics 侧
        bridge.persist()                      # degraded 标记落库
    """

    def __init__(self, conn, batch_ref: str) -> None:
        self._conn = conn
        self._repo = BatchRepository(conn)
        self.batch_ref = batch_ref
        #: 契约字段：写回触发计数。降级批路径上必须恒为 0。
        self.writeback_calls = 0
        #: 以下三个由 apply_degraded_patch 置位，persist() 落库。
        self.degraded = False
        self.degraded_reason = ""
        self.affected_clauses: list = []

    @property
    def batch_status(self) -> Optional[str]:
        """契约字段：批次当前主状态（批次不存在返回 None）。"""
        record = self._repo.get(self.batch_ref)
        return record.state if record is not None else None

    def persist(self) -> BatchRecord:
        """把降级标记位落回 ``batches`` 表（只置位，不动主状态、不写回）。"""
        updated = self._repo.set_flags(self.batch_ref, degraded=bool(self.degraded))
        self._conn.commit()
        return updated


__all__ = [
    "ACTIONS",
    "ACTION_CLOSE_FLOWBACK",
    "ACTION_FETCH_DONE",
    "ACTION_JUDGE_DONE",
    "ACTION_RECTIFY_FLOWBACK",
    "ACTION_SUBMIT",
    "ACTION_WITHDRAW",
    "TERMINAL_STATES",
    "TRANSITION_TABLE",
    "VERDICT_FROZEN_STATES",
    "BatchStateMachine",
    "DegradedStoreBridge",
    "allowed_actions",
    "next_state",
]