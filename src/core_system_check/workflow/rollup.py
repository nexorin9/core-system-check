# -*- coding: utf-8 -*-
"""季度条款级汇总写回（任务 46 · M-G）：POST /api/v1/core-system-rollups。

质控科院级质控数据岗每季度一次全院汇总（spec §1 / §2⑤ / §8）：把条款级
达成率排行、连续不达标科室、未被任何检查项引用的条款空白清单写回台账。

* **出站协议**：与批次写回同一质控台账客户端
  （:class:`~core_system_check.workflow.writeback.QcLedgerClient`），
  ``POST {qc_base_url}/api/v1/core-system-rollups``，
  头 ``Authorization: Bearer $QC_API_TOKEN`` +
  ``Idempotency-Key: sha256(period|rule_set_version)``；
  body 含 ``period / clause_rank[] / consecutive_breach[] /
  uncovered_clauses[]``（+ ``rule_set_version``，幂等键成分随行走）。
* **统计来源注入**：排行 / 连续不达标 / 条款空白由并行代理的
  ``engine/statistics.py`` 产出——**本模块不 import engine.statistics**，
  以可注入的 ``rollup_payload_provider`` 回调消费
  （签名 ``provider(period, rule_set_version) -> Mapping``）。
* **口径不可比拒发**（spec §7⑤ / §8）：参与批次 ``rule_set_version``
  不一致 → 整批标「口径不可比」（``rollup_rejected`` 审计行）并拒发
  （:data:`~core_system_check.workflow.errors.E_ROLLUP_INCOMPARABLE`），
  **不产出排行**（provider 都不调用）、**台账无新增记录**（请求计数 = 0）。
* **确认闸语义复用**（任务 44 同一伦理底线）：汇总也要有对应确认记录才发
  ——确认对象是**汇总载荷快照哈希**（载荷变了旧确认同样失效），缺确认 →
  ``E_WRITEBACK_UNCONFIRMED``（403 语义），快照失效 →
  ``E_CONFIRM_SNAPSHOT_STALE``。确认记录以哨兵自然键登记进 confirmations
  表（``clause_code="ROLLUP"``、``batch_ref=`` 汇总幂等键），与判定行确认
  共用同一张表与同一套失效检测。

失败语义与批次写回一致（5xx / 超时退避 ≤2 次；422 / 4xx 不重试）；汇总
不进待写回队列（无 ``pending_writeback``——季度汇总是只读聚合的写回，
台账恢复后人工重发即可，重发同幂等键不产生第二份）。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from core_system_check.store.repo import ConfirmationRecord, ConfirmationRepository
from core_system_check.workflow.audit import (
    EVENT_CONFIRM,
    EVENT_ROLLUP,
    EVENT_ROLLUP_REJECTED,
    EVENT_WRITEBACK_FAILED,
    EVENT_WRITEBACK_RETRY,
    AuditChain,
)
from core_system_check.workflow.errors import (
    E_CONFIRM_SNAPSHOT_STALE,
    E_ROLLUP_INCOMPARABLE,
    E_WRITEBACK_UNCONFIRMED,
    WorkflowError,
)
from core_system_check.workflow.writeback import (
    DEFAULT_BACKOFF_BASE_MS,
    DEFAULT_MAX_RETRIES,
    QcLedgerClient,
    _send_with_retry,
)

#: spec §2⑤ 汇总接口路径。
QC_ROLLUPS_PATH = "/api/v1/core-system-rollups"

#: 汇总载荷必填键（缺任一 → E_FIELD_MISSING，不猜不补全）。
REQUIRED_ROLLUP_KEYS: tuple[str, ...] = (
    "clause_rank",
    "consecutive_breach",
    "uncovered_clauses",
)

#: 汇总确认的哨兵条款码（confirmations 表里与判定行确认区分开）。
ROLLUP_SENTINEL_CLAUSE = "ROLLUP"

#: 汇总载荷提供者契约：``provider(period, rule_set_version) -> payload``。
#: 生产实现来自 engine/statistics.py（并行代理），本模块只认签名不 import。
RollupPayloadProvider = Callable[[str, str], Mapping[str, Any]]


# ---------------------------------------------------------------------------
# 幂等键与载荷快照
# ---------------------------------------------------------------------------


def rollup_idempotency_key(period: str, rule_set_version: str) -> str:
    """汇总幂等键 = sha256(period|rule_set_version)（spec §2⑤）。"""
    return hashlib.sha256(
        f"{period}|{rule_set_version}".encode("utf-8")
    ).hexdigest()


def rollup_payload_hash(payload: Mapping[str, Any]) -> str:
    """汇总载荷的规范化快照哈希（确认时点存证；载荷变了哈希对不上）。"""
    material = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 口径一致性（参与批次的 rule_set_version 必须一致）
# ---------------------------------------------------------------------------


def participating_versions(conn, period: str) -> tuple[str, ...]:
    """一个期间全部批次（主表 + 归档表）的 rule_set_version 集合（排序去重）。"""
    versions: set[str] = set()
    for table in ("batches", "batches_archive"):
        for row in conn.execute(
            f"SELECT DISTINCT rule_set_version FROM {table} WHERE period = ?", (period,)
        ).fetchall():
            versions.add(str(row[0]))
    return tuple(sorted(versions))


# ---------------------------------------------------------------------------
# 汇总确认闸（403 语义复用；快照失效同判定行确认）
# ---------------------------------------------------------------------------


def confirm_rollup(
    conn,
    period: str,
    rule_set_version: str,
    payload: Mapping[str, Any],
    confirmed_by: str,
    *,
    confirmed_at: Optional[str] = None,
    commit: bool = True,
) -> ConfirmationRecord:
    """登记一次汇总确认：确认人 + 确认时间 + 汇总载荷快照哈希。"""
    key = rollup_idempotency_key(period, rule_set_version)
    snapshot = rollup_payload_hash(payload)
    record = ConfirmationRepository(conn).add_record(
        key, ROLLUP_SENTINEL_CLAUSE, "", "", None, confirmed_by, snapshot, confirmed_at
    )
    AuditChain(conn).record(
        EVENT_CONFIRM,
        {
            "scope": "rollup",
            "period": period,
            "rule_set_version": rule_set_version,
            "payload_hash": snapshot,
            "confirmation_id": record.id,
        },
        batch_ref=key,
        actor=record.confirmed_by,
    )
    if commit:
        conn.commit()
    return record


def require_rollup_confirmed(
    conn, period: str, rule_set_version: str, payload: Mapping[str, Any]
) -> ConfirmationRecord:
    """汇总写回前置检查：缺确认 → 403 语义拒发；载荷变化 → 旧确认失效。"""
    key = rollup_idempotency_key(period, rule_set_version)
    record = ConfirmationRepository(conn).latest_natural(
        key, ROLLUP_SENTINEL_CLAUSE, "", "", None
    )
    if record is None:
        raise WorkflowError(
            E_WRITEBACK_UNCONFIRMED,
            f"该汇总尚未确认：{period} @ {rule_set_version}"
            "（汇总写回须经院级质控数据岗确认，确认闸拒发）",
        )
    if record.snapshot_hash != rollup_payload_hash(payload):
        raise WorkflowError(
            E_CONFIRM_SNAPSHOT_STALE,
            f"汇总内容在确认后发生变化，旧确认失效须重新确认：{period} @ {rule_set_version}",
        )
    return record


# ---------------------------------------------------------------------------
# 写回入口
# ---------------------------------------------------------------------------


@dataclass
class RollupOutcome:
    """一次汇总写回的结果（口径不可比 / 未确认走异常，不在结果对象里）。"""

    period: str
    rule_set_version: str
    ok: bool
    duplicate: bool = False
    error_code: str = ""
    detail: str = ""
    attempts: int = 0
    backoff_schedule_ms: tuple[int, ...] = ()
    ledger_result: Optional[dict] = None


def writeback_rollup(
    conn,
    period: str,
    rule_set_version: str,
    *,
    payload_provider: RollupPayloadProvider,
    client: Optional[QcLedgerClient] = None,
    actor: str = "system",
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_base_ms: int = DEFAULT_BACKOFF_BASE_MS,
    sleep: Callable[[float], None] = time.sleep,
    commit: bool = True,
) -> RollupOutcome:
    """季度汇总写回：口径检查 → 载荷（注入）→ 确认闸 → 幂等 POST。

    口径不可比（参与批次版本不一致）→ 抛 ``E_ROLLUP_INCOMPARABLE``：
    整批标「口径不可比」（``rollup_rejected`` 审计行）、不产出排行、
    台账无新增记录。
    """
    audit = AuditChain(conn)

    # 1) 口径检查：版本不一致整批拒发——排行根本不产出（provider 不调用）。
    versions = participating_versions(conn, period)
    mismatched = tuple(version for version in versions if version != rule_set_version)
    if mismatched:
        audit.record(
            EVENT_ROLLUP_REJECTED,
            {
                "period": period,
                "rule_set_version": rule_set_version,
                "participating_versions": list(versions),
                "mismatched_versions": list(mismatched),
                "note": "口径不可比：整批拒发，不产出排行，台账无新增记录",
            },
            batch_ref="",
            actor=actor,
        )
        if commit:
            conn.commit()
        raise WorkflowError(
            E_ROLLUP_INCOMPARABLE,
            f"期间 {period} 参与批次的 rule_set_version {list(mismatched)} 与目标口径 "
            f"{rule_set_version} 不一致，口径不可比，汇总拒发",
        )

    # 2) 载荷：统计由并行代理的 engine/statistics.py 产出，注入消费。
    payload = dict(payload_provider(period, rule_set_version))
    missing = tuple(key for key in REQUIRED_ROLLUP_KEYS if key not in payload)
    if missing:
        raise WorkflowError("E_FIELD_MISSING", f"汇总载荷缺少必填字段：{list(missing)}")

    # 3) 确认闸（403 语义复用）：汇总载荷快照必须已确认且未失效。
    require_rollup_confirmed(conn, period, rule_set_version, payload)

    # 4) 出站：同一质控台账客户端 + 幂等键 sha256(period|rule_set_version)。
    key = rollup_idempotency_key(period, rule_set_version)
    body = {
        "period": period,
        "rule_set_version": rule_set_version,
        "clause_rank": payload["clause_rank"],
        "consecutive_breach": payload["consecutive_breach"],
        "uncovered_clauses": payload["uncovered_clauses"],
    }
    send_client = client if client is not None else QcLedgerClient()

    def _on_retry(attempt: int, failure: Any, delay_ms: int) -> None:
        audit.record(
            EVENT_WRITEBACK_RETRY,
            {
                "scope": "rollup",
                "attempt": attempt,
                "error_code": failure.error_code,
                "detail": failure.detail,
                "backoff_ms": delay_ms,
                "idempotency_key": key,
            },
            batch_ref=key,
            actor=actor,
        )
        conn.commit()

    response, failure, attempts, delays = _send_with_retry(
        send_client,
        QC_ROLLUPS_PATH,
        body,
        key,
        max_retries=max_retries,
        backoff_base_ms=backoff_base_ms,
        sleep=sleep,
        on_retry=_on_retry,
    )

    if response is not None:
        duplicate = response.status_code == 409
        try:
            ledger_result = response.json()
        except ValueError:
            ledger_result = {}
        audit.record(
            EVENT_ROLLUP,
            {
                "ok": True,
                "duplicate": duplicate,
                "http_status": response.status_code,
                "period": period,
                "rule_set_version": rule_set_version,
                "clause_rank_count": len(body["clause_rank"]),
                "consecutive_breach_count": len(body["consecutive_breach"]),
                "uncovered_clauses_count": len(body["uncovered_clauses"]),
                "attempts": attempts,
                "backoff_schedule_ms": list(delays),
                "idempotency_key": key,
                "ledger_result": ledger_result if isinstance(ledger_result, dict) else {},
            },
            batch_ref=key,
            actor=actor,
        )
        if commit:
            conn.commit()
        return RollupOutcome(
            period=period,
            rule_set_version=rule_set_version,
            ok=True,
            duplicate=duplicate,
            attempts=attempts,
            backoff_schedule_ms=delays,
            ledger_result=ledger_result if isinstance(ledger_result, dict) else None,
        )

    # 终态失败：汇总不进待写回队列，落审计后即可人工重发（同幂等键不产生第二份）。
    audit.record(
        EVENT_WRITEBACK_FAILED,
        {
            "ok": False,
            "scope": "rollup",
            "error_code": failure.error_code,
            "detail": failure.detail,
            "http_status": failure.http_status,
            "invalid_fields": list(failure.invalid_fields),
            "attempts": attempts,
            "backoff_schedule_ms": list(delays),
            "idempotency_key": key,
        },
        batch_ref=key,
        actor=actor,
    )
    if commit:
        conn.commit()
    return RollupOutcome(
        period=period,
        rule_set_version=rule_set_version,
        ok=False,
        error_code=failure.error_code,
        detail=failure.detail,
        attempts=attempts,
        backoff_schedule_ms=delays,
    )


__all__ = [
    "REQUIRED_ROLLUP_KEYS",
    "QC_ROLLUPS_PATH",
    "ROLLUP_SENTINEL_CLAUSE",
    "RollupOutcome",
    "RollupPayloadProvider",
    "confirm_rollup",
    "participating_versions",
    "require_rollup_confirmed",
    "rollup_idempotency_key",
    "rollup_payload_hash",
    "writeback_rollup",
]