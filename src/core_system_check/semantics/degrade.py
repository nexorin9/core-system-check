"""降级路径（任务 38）：模型不可达 → 语义条款全待人工 + 降级批标记 + 不推进不写回。

spec §9 降级路径：模型不可达（任一一类错误码终态失败）→ CS-R14 全部标
「待人工判定」→ 批次打「降级批」标记 → **不产出任何自动结论、不推进任何
状态、不触发写回**；CS-R01–R13 照常出结论并标「部分降级」。

「降级批」是**与主状态并存的标记位，不是独立状态**：本模块只定义数据与
契约函数（:func:`build_degraded_batch_patch` 返回「状态不变 + 标记位置位」
的补丁结构），供 store 批次表与界面徽标消费；store/ 与 ui/ 的接线由并行
代理负责，本模块不写它们。

显式可见三处（数据侧落地，UI / 导出接线由后续任务消费）：

1. 窗口托盘徽标：:func:`degraded_tray_badge`；
2. 批次摘要：:data:`DEGRADED_SUMMARY_TEXT`（补丁内 ``summary_text``）；
3. 导出行降级标注字段：:func:`degraded_export_annotation`。

恢复路径：模型恢复后重跑 CS-R14 判定，:func:`replace_degraded_verdicts`
把旧的「待人工（降级）」行替换为新结论；全部补齐后降级标记可清除。
注意 spec §9 人工责任边界：替换进去的模型结论**仍待人工确认**
（``manual_confirmation_required=True``），不自动写回。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from core_system_check.engine.verdicts import VERDICT_PENDING
from core_system_check.semantics.judge import SemanticOutcome

#: 语义通道专属条款（模型只占这一席）。
SEMANTIC_CLAUSE_CODE = "CS-R14"

#: 批次摘要文本（显式可见三处之一；测试断言含降级标记）。
DEGRADED_SUMMARY_TEXT = (
    "本批为降级批：模型不可达，CS-R14 全部待人工；CS-R01–R13 部分降级照常出结论"
)

#: 降级批不推进状态时的批次状态（桩语义：状态机不得越过「待科室确认」）。
HELD_BATCH_STATUS = "待科室确认"


@dataclass(frozen=True)
class DegradedBatchPatch:
    """「状态不变 + 标记位置位」的批次补丁（store 批次表消费）。

    * ``degraded`` / ``degraded_reason`` / ``affected_clauses`` —— 降级标记
      本体（与主状态并存的标记位）；
    * ``batch_status`` —— 批次状态**保持不变**（``status_advanced=False``、
      ``writeback_allowed=False``：不推进、不写回）；
    * ``partial_degradation`` —— 确定性条款（CS-R01–R13）照常出结论并标
      「部分降级」；
    * ``summary_text`` / ``export_annotation`` / ``tray_badge`` —— 显式可见
      三处的数据。
    """

    degraded: bool
    degraded_reason: str
    affected_clauses: tuple[str, ...]
    batch_status: str
    status_advanced: bool
    writeback_allowed: bool
    partial_degradation: bool
    summary_text: str
    export_annotation: dict
    tray_badge: dict

    def as_dict(self) -> dict:
        return {
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "affected_clauses": list(self.affected_clauses),
            "batch_status": self.batch_status,
            "status_advanced": self.status_advanced,
            "writeback_allowed": self.writeback_allowed,
            "partial_degradation": self.partial_degradation,
            "summary_text": self.summary_text,
            "export_annotation": dict(self.export_annotation),
            "tray_badge": dict(self.tray_badge),
        }


def degraded_tray_badge(patch: DegradedBatchPatch) -> dict:
    """窗口托盘徽标数据（三处可见之一）。"""
    return {
        "text": "降级批",
        "tooltip": patch.summary_text,
        "affected_clauses": list(patch.affected_clauses),
    }


def degraded_export_annotation(patch: DegradedBatchPatch) -> dict:
    """导出行的降级标注字段（三处可见之一）。"""
    return {
        "degraded": True,
        "degraded_reason": patch.degraded_reason,
        "affected_clauses": list(patch.affected_clauses),
        "note": patch.summary_text,
    }


def build_degraded_batch_patch(
    *,
    degraded_reason: str,
    affected_clauses: Iterable[str] = (SEMANTIC_CLAUSE_CODE,),
) -> DegradedBatchPatch:
    """模型不可达终态失败时构造降级批补丁：**状态不变 + 标记位置位**。"""
    clauses = tuple(affected_clauses) or (SEMANTIC_CLAUSE_CODE,)
    patch = DegradedBatchPatch(
        degraded=True,
        degraded_reason=degraded_reason,
        affected_clauses=clauses,
        batch_status=HELD_BATCH_STATUS,
        status_advanced=False,
        writeback_allowed=False,
        partial_degradation=True,
        summary_text=DEGRADED_SUMMARY_TEXT,
        export_annotation={},
        tray_badge={},
    )
    # 徽标与导出标注依赖补丁本体，构造后回填（frozen → 用 object 替换字段值）。
    object.__setattr__(patch, "export_annotation", degraded_export_annotation(patch))
    object.__setattr__(patch, "tray_badge", degraded_tray_badge(patch))
    return patch


def pending_manual_row(clause_code: str, record_id: str, reason_code: str) -> dict:
    """一条「待人工（降级）」判定行。"""
    return {
        "clause_code": clause_code,
        "record_id": record_id,
        "verdict": VERDICT_PENDING,
        "reason_code": reason_code,
        "degraded_pending": True,
        "manual_confirmation_required": True,
    }


def degraded_rows_from_outcomes(
    outcomes: Iterable[SemanticOutcome],
    *,
    clause_code: str = SEMANTIC_CLAUSE_CODE,
) -> list[dict]:
    """语义判定结果 → 降级行集合。

    规则（任务 38 步骤 1 / 6）：模型不可达或任何终态失败 → 该记录**全待人工**，
    不产出自动结论；模型成功给出结论的行不在此处落地（由正常判定路径处理，
    但仍 ``manual_confirmation_required=True``）。
    """
    rows: list[dict] = []
    for outcome in outcomes:
        if outcome.ok and outcome.verdict in ("达标", "不达标", VERDICT_PENDING):
            # 模型有结论：不算降级行，但一律待人工确认（人工责任边界）。
            rows.append(
                {
                    "clause_code": outcome.clause_code or clause_code,
                    "record_id": outcome.record_id,
                    "verdict": outcome.verdict,
                    "evidence_span": outcome.evidence_span,
                    "confidence": outcome.confidence,
                    "reason_code": outcome.reason_code,
                    "degraded_pending": False,
                    "manual_confirmation_required": True,
                }
            )
        else:
            rows.append(
                pending_manual_row(
                    outcome.clause_code or clause_code,
                    outcome.record_id,
                    outcome.error_code or "E_MODEL_UNREACHABLE",
                )
            )
    return rows


def apply_degraded_patch(store: object, patch: DegradedBatchPatch) -> None:
    """把降级补丁应用到批次存储桩：**只置标记位，不写回、不推进状态**。

    契约（测试用假写回计数器 / 状态机桩断言）：调用本函数后
    ``store.writeback_calls`` 必须仍为 0，``store.batch_status`` 必须仍是
    「待科室确认」（不得越过）。store 侧的真实实现由 store-agent 落地，
    这里只定义数据与函数。
    """
    if getattr(store, "writeback_calls", 0) != 0:
        raise RuntimeError("降级批不得触发写回：writeback_calls 必须为 0")
    status = getattr(store, "batch_status", None)
    if status is not None and status != HELD_BATCH_STATUS:
        raise RuntimeError(f"降级批不得推进批次状态：当前状态 {status!r} 已越过 {HELD_BATCH_STATUS!r}")
    # 只置标记位（与主状态并存），不触碰 batch_status / 不调任何写回入口。
    store.degraded = True
    store.degraded_reason = patch.degraded_reason
    store.affected_clauses = list(patch.affected_clauses)


def replace_degraded_verdicts(
    rows: Iterable[dict],
    outcomes: Iterable[SemanticOutcome],
) -> tuple[list[dict], bool]:
    """恢复路径：模型恢复后重跑，用新结论替换旧的「待人工（降级）」行。

    返回 ``(新行集合, still_degraded)``：

    * 旧降级行（``degraded_pending=True``）遇到成功结论 → 结论替换进去，
      ``degraded_pending`` 清除，但 ``manual_confirmation_required`` 保持
      True（模型结论一律待人工确认，不自动写回）；
    * 仍有降级行未补齐 → ``still_degraded=True``，降级标记保留；
    * 全部补齐 → ``still_degraded=False``，降级标记可清除。
    """
    by_record: dict[str, SemanticOutcome] = {}
    for outcome in outcomes:
        if outcome.record_id:
            by_record[outcome.record_id] = outcome

    new_rows: list[dict] = []
    still_degraded = False
    for row in rows:
        if not row.get("degraded_pending"):
            new_rows.append(dict(row))
            continue
        outcome = by_record.get(str(row.get("record_id", "")))
        if outcome is not None and outcome.ok and outcome.verdict in ("达标", "不达标", VERDICT_PENDING):
            replaced = dict(row)
            replaced.update(
                {
                    "verdict": outcome.verdict,
                    "evidence_span": outcome.evidence_span,
                    "confidence": outcome.confidence,
                    "reason_code": outcome.reason_code,
                    "degraded_pending": False,
                    "manual_confirmation_required": True,
                }
            )
            new_rows.append(replaced)
        else:
            still_degraded = True
            new_rows.append(dict(row))
    return new_rows, still_degraded