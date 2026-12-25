# -*- coding: utf-8 -*-
"""只增不改审计链封装（任务 45 · M-G）。

飞检与内审语境下，核查底稿必须能自证：这条结论是哪条规则、按哪个口径版本、
用什么参数、依据哪段原文、哪条记录、模型怎么判的、谁确认的、状态怎么变的。

本模块在 :class:`core_system_check.store.repo.AuditRepository`（INSERT-only）
之上做 workflow 侧封装：

* **代码层双保险**：:class:`AuditChain` 只提供 ``record`` / ``correct`` / 查询
  方法，没有任何 update / delete / modify 路径；数据库层触发器
  （``store/db.py`` 的 ``audit_no_update`` / ``audit_no_delete``）兜底——
  绕过封装直接写 UPDATE/DELETE SQL 也会被 SQLite 拒绝。
* **更正留痕**：更正以新审计行表达并以 ``prev_audit_id`` 引用被更正行，
  原行不可变（:meth:`AuditChain.correct`）。
* **字段齐全可导出**：:func:`to_export_rows` 把审计行展开成《核查底稿》行，
  列含 条款号 / 依据原文摘录 / 证据行 / 算子参数 / 规则集版本 / 模型调用
  元数据 / 确认人 / 确认时间 / 前后状态 / 操作类型（:data:`AUDIT_EXPORT_COLUMNS`）。

事务边界与 store 层一致：本模块写方法**不自行 commit**，由 workflow 各入口
（状态机推进 / 确认 / 撤回 / 写回 / 回流 / 汇总）在动作边界统一提交——
「状态变化 + 审计行」必须落进同一个事务。

模型调用元数据（semantics 的 audit 结构）经 payload 注入，缺省空——
workflow 不 import semantics/，由调用方把 :func:`core_system_check.semantics.audit.build_audit_metadata`
的产物放进 ``model_metadata`` 键。
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping, Optional

from core_system_check.engine.verdicts import VerdictRow
from core_system_check.store.repo import AuditRecord, AuditRepository

# ---------------------------------------------------------------------------
# 操作类型（event_type 常量；审计链按类型读出全部动作）
# ---------------------------------------------------------------------------

EVENT_CONFIRM = "confirm"                      # 科主任逐条确认（任务 44）
EVENT_WITHDRAW = "withdraw"                    # 确认人撤回（任务 43/44）
EVENT_STATE_TRANSITION = "state_transition"    # 批次状态跃迁（任务 43）
EVENT_WRITEBACK = "writeback"                  # 写回成功（含 409 幂等命中，任务 11）
EVENT_WRITEBACK_RETRY = "writeback_retry"      # 写回退避重试（每次重试一条，任务 11）
EVENT_WRITEBACK_FAILED = "writeback_failed"    # 写回终态失败（422 / 4xx / 退避超次，任务 11）
EVENT_RECTIFY_FLOWBACK = "rectify_flowback"    # 整改任务单回流 →「整改中」（任务 46）
EVENT_CLOSE_FLOWBACK = "close_flowback"        # 整改完成回流 →「已闭环」（任务 46）
EVENT_ROLLUP = "rollup"                        # 季度汇总写回（任务 46）
EVENT_ROLLUP_REJECTED = "rollup_rejected"      # 季度汇总拒发（口径不可比，任务 46）
EVENT_CORRECTION = "correction"                # 更正（新行引用原行 audit_id）
EVENT_ARCHIVE = "archive"                      # 月度归档（任务 49 侧消费时落）
EVENT_VERDICT_ROW = "verdict_row_persisted"    # 判定行落库（跑批流水线，store 测试已在用）

#: 全部操作类型（文档与测试引用）。
ALL_EVENT_TYPES: tuple[str, ...] = (
    EVENT_CONFIRM,
    EVENT_WITHDRAW,
    EVENT_STATE_TRANSITION,
    EVENT_WRITEBACK,
    EVENT_WRITEBACK_RETRY,
    EVENT_WRITEBACK_FAILED,
    EVENT_RECTIFY_FLOWBACK,
    EVENT_CLOSE_FLOWBACK,
    EVENT_ROLLUP,
    EVENT_ROLLUP_REJECTED,
    EVENT_CORRECTION,
    EVENT_ARCHIVE,
    EVENT_VERDICT_ROW,
)


# ---------------------------------------------------------------------------
# 审计字段（payload 约定键；to_export_rows 按这些键展开底稿列）
# ---------------------------------------------------------------------------

def verdict_payload(
    row: VerdictRow,
    *,
    model_metadata: Optional[Mapping[str, Any]] = None,
    confirmed_by: str = "",
    confirmed_at: str = "",
    from_state: str = "",
    to_state: str = "",
    extra: Optional[Mapping[str, Any]] = None,
) -> dict:
    """判定行 → 审计 payload（字段齐全，导出即底稿）。

    覆盖 spec §5「安全审计」点名的全部字段：条款号 / 依据原文摘录 / 证据行 /
    算子参数 / 规则集版本 / 模型调用元数据（缺省空）/ 确认人 / 确认时间 /
    前后状态。操作类型由 :class:`AuditChain.record` 的 ``event_type`` 承载。
    """
    payload: dict[str, Any] = {
        "clause_code": row.clause_code,
        "ward_code": row.ward_code,
        "staff_id": row.staff_id,
        "staff_name": row.staff_name,
        "day": None if row.day is None else row.day.isoformat(),
        "verdict": row.verdict,
        "reason_code": row.reason_code,
        # 依据原文摘录（文档号 + 文号 + 条款 + 摘要）
        "basis_doc": row.basis_doc,
        "basis_no": row.basis_no,
        "basis_clause": row.basis_clause,
        "basis_text": row.basis_text,
        # 证据行（源文件 + 行号 + 原文 + 记录定位键）
        "evidence": [
            {
                "source_file": item.source_file,
                "line_no": item.line_no,
                "text": item.text,
                "record_id": item.record_id,
            }
            for item in row.evidence
        ],
        "evidence_line_no": row.evidence_line_no,
        "evidence_text": row.evidence_text,
        # 算子参数 + 判定路径 + 规则集版本
        "operator_params": dict(row.operator_params),
        "decision_path": list(row.decision_path),
        "rule_set_version": row.rule_set_version,
        "denominator_note": row.denominator_note,
        "subject_id": row.subject_id,
        "subject_type": row.subject_type,
        # 模型调用元数据（semantics 的 audit 结构可注入，默认空）
        "model_metadata": dict(model_metadata or {}),
        # 确认人 / 确认时间 / 前后状态
        "confirmed_by": confirmed_by,
        "confirmed_at": confirmed_at,
        "from_state": from_state,
        "to_state": to_state,
    }
    if extra:
        payload.update(dict(extra))
    return payload


#: 底稿导出列（to_export_rows 的列序契约）。
AUDIT_EXPORT_COLUMNS: tuple[str, ...] = (
    "audit_id",
    "created_at",
    "batch_ref",
    "event_type",
    "actor",
    "clause_code",
    "basis_no",
    "basis_clause",
    "basis_text",
    "evidence_line_no",
    "evidence_text",
    "operator_params",
    "decision_path",
    "rule_set_version",
    "model_metadata",
    "confirmed_by",
    "confirmed_at",
    "from_state",
    "to_state",
    "prev_audit_id",
    "detail",
)

#: payload 中已有专属导出列、不再进 ``detail`` 的键。
_EXPORTED_KEYS = frozenset(
    key
    for key in (
        "clause_code", "basis_no", "basis_clause", "basis_text",
        "evidence_line_no", "evidence_text", "operator_params", "decision_path",
        "rule_set_version", "model_metadata", "confirmed_by", "confirmed_at",
        "from_state", "to_state",
    )
)


def to_export_rows(records: Iterable[AuditRecord]) -> list[dict]:
    """审计行 → 《本批核查底稿》导出行（列见 :data:`AUDIT_EXPORT_COLUMNS`）。

    * ``operator_params`` / ``decision_path`` / ``model_metadata`` / ``evidence``
      以规范化 JSON 字符串落列（``ensure_ascii=False``，中文直读）；
    * payload 里其余键收进 ``detail``（JSON），底稿行不丢信息；
    * 纯函数，不碰存储。
    """
    rows: list[dict] = []
    for record in records:
        payload = record.payload or {}
        rest = {key: value for key, value in payload.items() if key not in _EXPORTED_KEYS}

        def _json(key: str) -> str:
            if key not in payload:
                return ""
            return json.dumps(payload[key], ensure_ascii=False, sort_keys=True)

        rows.append(
            {
                "audit_id": str(record.audit_id),
                "created_at": record.created_at,
                "batch_ref": record.batch_ref,
                "event_type": record.event_type,
                "actor": record.actor,
                "clause_code": str(payload.get("clause_code", "")),
                "basis_no": str(payload.get("basis_no", "")),
                "basis_clause": str(payload.get("basis_clause", "")),
                "basis_text": str(payload.get("basis_text", "")),
                "evidence_line_no": str(payload.get("evidence_line_no", "")),
                "evidence_text": str(payload.get("evidence_text", "")),
                "operator_params": _json("operator_params"),
                "decision_path": _json("decision_path"),
                "rule_set_version": str(payload.get("rule_set_version", "")),
                "model_metadata": _json("model_metadata"),
                "confirmed_by": str(payload.get("confirmed_by", "")),
                "confirmed_at": str(payload.get("confirmed_at", "")),
                "from_state": str(payload.get("from_state", "")),
                "to_state": str(payload.get("to_state", "")),
                "prev_audit_id": "" if record.prev_audit_id is None else str(record.prev_audit_id),
                "detail": json.dumps(rest, ensure_ascii=False, sort_keys=True) if rest else "",
            }
        )
    return rows


# ---------------------------------------------------------------------------
# AuditChain：workflow 侧审计封装（INSERT-only）
# ---------------------------------------------------------------------------


class AuditChain:
    """审计链封装——**只增不改**。

    本类刻意不提供任何 update / delete / modify 方法（测试会按禁用方法名
    扫描公开接口）；底层 :class:`AuditRepository` 同样只增，数据库触发器
    第三层兜底。
    """

    def __init__(self, conn) -> None:
        self._conn = conn
        self._repo = AuditRepository(conn)

    # --- 写入（只增 / 更正） -------------------------------------------------

    def record(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        batch_ref: str = "",
        actor: str = "",
        prev_audit_id: Optional[int] = None,
    ) -> int:
        """追加一条审计行，返回 ``audit_id``（不 commit，调用方控制事务）。"""
        if event_type not in ALL_EVENT_TYPES:
            # 不静默接受未登记的操作类型——审计链的类型集合是闭集。
            raise ValueError(
                f"未登记的审计操作类型 {event_type!r}；合法类型：{list(ALL_EVENT_TYPES)}"
            )
        return self._repo.append(
            event_type, payload, batch_ref=batch_ref, actor=actor, prev_audit_id=prev_audit_id
        )

    def correct(
        self,
        original_audit_id: int,
        event_type: str,
        payload: Mapping[str, Any],
        actor: str = "",
    ) -> int:
        """更正留痕：新行引用被更正行 ``audit_id``（原行不可变）。

        ``prev_audit_id`` 由底层仓储写在新行上——「本行是对原行的更正」这一
        事实随行走，不再另记一条 correction 行（避免同一次更正产生两条语义
        重叠的审计行）。
        """
        return self._repo.correct(original_audit_id, event_type, payload, actor=actor)

    # --- 查询 -----------------------------------------------------------------

    def chain(self, batch_ref: str) -> list[AuditRecord]:
        """一个批次的全部审计行（按 audit_id 时间序读出）。"""
        return self._repo.list_for_batch(batch_ref)

    def all(self) -> list[AuditRecord]:
        """全库审计行（按 audit_id 时间序）。"""
        return self._repo.list_all()

    def find(
        self,
        batch_ref: str = "",
        event_type: str = "",
        task_ref: str = "",
    ) -> list[AuditRecord]:
        """按批次 / 操作类型 / 任务单回指过滤审计行（整改回流幂等检测用）。"""
        found = self._repo.list_for_batch(batch_ref) if batch_ref else self._repo.list_all()
        if event_type:
            found = [item for item in found if item.event_type == event_type]
        if task_ref:
            found = [item for item in found if item.payload.get("task_ref") == task_ref]
        return found

    def count(self) -> int:
        return self._repo.count()

    def get(self, audit_id: int) -> Optional[AuditRecord]:
        return self._repo.get(audit_id)


__all__ = [
    "ALL_EVENT_TYPES",
    "AUDIT_EXPORT_COLUMNS",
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
    "AuditChain",
    "to_export_rows",
    "verdict_payload",
]