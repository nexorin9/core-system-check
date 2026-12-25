"""判定内核（M-C）：算子框架、判定行模型、跨源合并、工作日历口径与五节点流水线。

公开入口（任务 8）：

* :func:`core_system_check.engine.pipeline.run_records` —— CLI / 界面消费内部结构；
* :func:`core_system_check.engine.pipeline.run_case` —— 金标准 ``input`` 形态直喂
  （任务 9 对拍复用）。
"""

from core_system_check.engine.calendar import EngineCalendar
from core_system_check.engine.merge import MergeResult, RecordConflict, merge_sources
from core_system_check.engine.operators import (
    OPERATORS,
    OperatorContext,
    OperatorResult,
    run_operator,
)
from core_system_check.engine.pipeline import (
    PipelineContext,
    PipelineResult,
    RejectEntry,
    run_case,
    run_records,
)
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    EvidenceRef,
    VerdictRow,
    compliance_by_clause,
)

__all__ = [
    "EngineCalendar",
    "MergeResult",
    "OPERATORS",
    "OperatorContext",
    "OperatorResult",
    "PipelineContext",
    "PipelineResult",
    "RecordConflict",
    "RejectEntry",
    "VERDICT_EXEMPT",
    "VERDICT_FAIL",
    "VERDICT_PASS",
    "VERDICT_PENDING",
    "EvidenceRef",
    "VerdictRow",
    "compliance_by_clause",
    "merge_sources",
    "run_case",
    "run_operator",
    "run_records",
]