# -*- coding: utf-8 -*-
"""确认与写回闭环（M-G，任务 43–46）。

模块分工（对齐 plan.md §3 ``workflow/ states.py confirm.py writeback.py audit.py``，
任务 46 的整改回流与季度汇总另落 ``closure.py`` / ``rollup.py``）：

* :mod:`core_system_check.workflow.states` —— 批次 6 态显式转移表 +
  非法跃迁报错（``E_STATE_TRANSITION_REJECTED``）+ 标记位并存
  （部分失败 / 降级批 / 待写回），含 ``apply_degraded_patch`` 契约适配桥；
* :mod:`core_system_check.workflow.audit` —— 只增不改审计链封装
  （代码层无 UPDATE/DELETE 路径 + 表级触发器双保险），更正以新行引用
  原行 ``audit_id``，审计字段齐全可导出为核查底稿；
* :mod:`core_system_check.workflow.confirm` —— 科主任逐条确认与撤回 +
  无确认拒写（403 语义 ``E_WRITEBACK_UNCONFIRMED``）+ 确认快照失效检测；
* :mod:`core_system_check.workflow.writeback` —— 幂等写回质控台账
  （``Idempotency-Key: sha256(病区|期间|规则集版本)``）+ 409/422/5xx/超时
  失败语义 + 退避 ≤2 次 + ``pending_writeback`` 队列重放；
* :mod:`core_system_check.workflow.closure` —— 整改回流闭环
  （已提交→整改中→已闭环 + 闭环计数回指 task_ref + 重复回流幂等）；
* :mod:`core_system_check.workflow.rollup` —— 季度条款级汇总写回
  （口径不可比拒发 ``E_ROLLUP_INCOMPARABLE`` + 汇总确认闸复用 403 语义）。

依赖纪律：workflow 不 import reporting/（整改草稿经 ``draft_provider``
注入）也不 import engine.statistics（汇总载荷经 ``rollup_payload_provider``
注入）——这两个模块由并行代理实现，本包只认签名契约。
"""

from core_system_check.workflow.audit import (
    ALL_EVENT_TYPES,
    AUDIT_EXPORT_COLUMNS,
    EVENT_ARCHIVE,
    EVENT_CLOSE_FLOWBACK,
    EVENT_CONFIRM,
    EVENT_CORRECTION,
    EVENT_RECTIFY_FLOWBACK,
    EVENT_ROLLUP,
    EVENT_ROLLUP_REJECTED,
    EVENT_STATE_TRANSITION,
    EVENT_VERDICT_ROW,
    EVENT_WITHDRAW,
    EVENT_WRITEBACK,
    EVENT_WRITEBACK_FAILED,
    EVENT_WRITEBACK_RETRY,
    AuditChain,
    to_export_rows,
    verdict_payload,
)
from core_system_check.workflow.confirm import (
    CONFIRM_MISSING,
    CONFIRM_STALE,
    CONFIRM_VALID,
    confirm_row,
    confirmation_state,
    latest_confirmation,
    require_confirmed,
    withdraw_batch,
    withdraw_row,
)
from core_system_check.workflow.closure import (
    FlowbackResult,
    closure_count,
    closed_task_refs,
    close_flowback,
    rectify_flowback,
)
from core_system_check.workflow.errors import (
    ALL_WORKFLOW_CODES,
    E_BATCH_NOT_FOUND,
    E_CONFIRM_SNAPSHOT_STALE,
    E_CONFIRMATION_NOT_FOUND,
    E_ROLLUP_INCOMPARABLE,
    E_STATE_TRANSITION_REJECTED,
    E_WRITEBACK_DEGRADED_BLOCKED,
    E_WRITEBACK_EXHAUSTED,
    E_WRITEBACK_HTTP_422,
    E_WRITEBACK_HTTP_4XX,
    E_WRITEBACK_HTTP_5XX,
    E_WRITEBACK_NOT_CONFIGURED,
    E_WRITEBACK_TIMEOUT,
    E_WRITEBACK_UNCONFIRMED,
    WORKFLOW_ERROR_CODES,
    WorkflowError,
)
from core_system_check.workflow.rollup import (
    QC_ROLLUPS_PATH,
    REQUIRED_ROLLUP_KEYS,
    ROLLUP_SENTINEL_CLAUSE,
    RollupOutcome,
    RollupPayloadProvider,
    confirm_rollup,
    participating_versions,
    require_rollup_confirmed,
    rollup_idempotency_key,
    rollup_payload_hash,
    writeback_rollup,
)
from core_system_check.workflow.states import (
    ACTIONS,
    ACTION_CLOSE_FLOWBACK,
    ACTION_FETCH_DONE,
    ACTION_JUDGE_DONE,
    ACTION_RECTIFY_FLOWBACK,
    ACTION_SUBMIT,
    ACTION_WITHDRAW,
    TERMINAL_STATES,
    TRANSITION_TABLE,
    VERDICT_FROZEN_STATES,
    BatchStateMachine,
    DegradedStoreBridge,
    allowed_actions,
    next_state,
)
from core_system_check.workflow.writeback import (
    QC_BATCHES_PATH,
    DraftProvider,
    QcLedgerClient,
    ReplayReport,
    WritebackOutcome,
    build_writeback_body,
    evidence_of,
    pending_writeback_count,
    replay_pending,
    rule_hit_of,
    writeback_batch,
    writeback_idempotency_key,
)

__all__ = [
    "ACTIONS",
    "ACTION_CLOSE_FLOWBACK",
    "ACTION_FETCH_DONE",
    "ACTION_JUDGE_DONE",
    "ACTION_RECTIFY_FLOWBACK",
    "ACTION_SUBMIT",
    "ACTION_WITHDRAW",
    "ALL_EVENT_TYPES",
    "ALL_WORKFLOW_CODES",
    "AUDIT_EXPORT_COLUMNS",
    "BatchStateMachine",
    "CONFIRM_MISSING",
    "CONFIRM_STALE",
    "CONFIRM_VALID",
    "DegradedStoreBridge",
    "E_BATCH_NOT_FOUND",
    "E_CONFIRM_SNAPSHOT_STALE",
    "E_CONFIRMATION_NOT_FOUND",
    "E_ROLLUP_INCOMPARABLE",
    "E_STATE_TRANSITION_REJECTED",
    "E_WRITEBACK_DEGRADED_BLOCKED",
    "E_WRITEBACK_EXHAUSTED",
    "E_WRITEBACK_HTTP_422",
    "E_WRITEBACK_HTTP_4XX",
    "E_WRITEBACK_HTTP_5XX",
    "E_WRITEBACK_NOT_CONFIGURED",
    "E_WRITEBACK_TIMEOUT",
    "E_WRITEBACK_UNCONFIRMED",
    "EVENT_ARCHIVE",
    "EVENT_CLOSE_FLOWBACK",
    "EVENT_CONFIRM",
    "EVENT_CORRECTION",
    "EVENT_RECTIFY_FLOWBACK",
    "EVENT_ROLLUP",
    "EVENT_ROLLUP_REJECTED",
    "EVENT_STATE_TRANSITION",
    "EVENT_VERDICT_ROW",
    "EVENT_WITHDRAW",
    "EVENT_WRITEBACK",
    "EVENT_WRITEBACK_FAILED",
    "EVENT_WRITEBACK_RETRY",
    "FlowbackResult",
    "QC_BATCHES_PATH",
    "QC_ROLLUPS_PATH",
    "REQUIRED_ROLLUP_KEYS",
    "ROLLUP_SENTINEL_CLAUSE",
    "ReplayReport",
    "RollupOutcome",
    "RollupPayloadProvider",
    "TERMINAL_STATES",
    "TRANSITION_TABLE",
    "VERDICT_FROZEN_STATES",
    "WORKFLOW_ERROR_CODES",
    "AuditChain",
    "DraftProvider",
    "QcLedgerClient",
    "WorkflowError",
    "WritebackOutcome",
    "allowed_actions",
    "build_writeback_body",
    "closure_count",
    "closed_task_refs",
    "close_flowback",
    "confirm_rollup",
    "confirm_row",
    "confirmation_state",
    "evidence_of",
    "latest_confirmation",
    "next_state",
    "participating_versions",
    "pending_writeback_count",
    "rectify_flowback",
    "require_confirmed",
    "require_rollup_confirmed",
    "replay_pending",
    "rollup_idempotency_key",
    "rollup_payload_hash",
    "rule_hit_of",
    "to_export_rows",
    "verdict_payload",
    "withdraw_batch",
    "withdraw_row",
    "writeback_batch",
    "writeback_idempotency_key",
    "writeback_rollup",
]
