# -*- coding: utf-8 -*-
"""幂等写回质控台账（任务 11 · M-G）：Idempotency-Key + 失败语义 + pending_writeback。

这是本产品真正改变业务状态的地方（spec §2④ / §5 / §8）：把**已确认的判定行**
幂等写回院内质控台账，生成整改任务单。

出站协议（真实实现；本环境无质控台账实例，以 httpx ``MockTransport`` 协议替身
在测试数据层验证出站请求形态——替身不是最终集成面，生产对接需
``QC_BASE_URL`` / ``QC_API_TOKEN``）：

* ``POST {qc_base_url}/api/v1/core-system-check-batches``；
* 头 ``Authorization: Bearer $QC_API_TOKEN``（config.py 读，**绝不回显**——
  异常文本一律过 :func:`core_system_check.config.redact`）；
* 头 ``Idempotency-Key: sha256(ward_code|period|rule_set_version)``——与本地
  ``batch_ref`` **同值**（store/db.py 模块头第 2 条）：本地批次与台账侧的
  「同一份」靠同一个键对齐；
* body 字段与 spec §2④ 一致：``batch_ref / ward_code / period /
  rule_set_version / rule_hits[] / evidence[] / rectification_drafts[] /
  confirmed_by / confirmed_at``。``rectification_drafts`` 来自
  ``reporting/drafts.py`` 的产物——**本模块不 import reporting/**，以可注入
  的 ``draft_provider`` 回调消费（签名见 :data:`DraftProvider`）。

失败语义（plan §6 写侧）：

* **409 = 已存在**：取首次结果（台账侧按幂等键回放首次响应），不产生第二份；
* **422 = 字段不合规**：**不重试**，进错误清单附不合规字段；
* **5xx 与超时（含建连失败）→ 指数退避 ≤2 次**（基数毫秒级可注入，
  ``delay = base * 2**(n-1)``，与 semantics 网关同一口径；``sleep`` 可注入）；
  超次置 ``pending_writeback`` 标记位（store batches 表）并在托盘可见
  （:func:`pending_writeback_count` 计数查询），**结论绝不丢**——判定行
  始终在本地 SQLite，重放走 :func:`replay_pending`。

确认闸在发送前服务端强制（:func:`core_system_check.workflow.confirm.require_confirmed`）：
缺确认记录 → ``E_WRITEBACK_UNCONFIRMED``（403 语义），快照失效 →
``E_CONFIRM_SNAPSHOT_STALE``；降级批 → ``E_WRITEBACK_DEGRADED_BLOCKED``
（spec §9：不推进、不写回）。写回成功且批次原为「待科室确认」→ 状态机推进
「已提交」（确认且写回成功驱动，任务 44）。

事务边界：写回成功 / 终态失败 / 每次退避重试都在动作边界落审计并提交
（状态变化 + 审计行同事务）。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import httpx

from core_system_check import config
from core_system_check.engine.verdicts import VerdictRow
from core_system_check.store.repo import (
    STATE_PENDING_CONFIRM,
    STATE_SUBMITTED,
    BatchRecord,
    BatchRepository,
    VerdictRepository,
)
from core_system_check.workflow.audit import (
    EVENT_WRITEBACK,
    EVENT_WRITEBACK_FAILED,
    EVENT_WRITEBACK_RETRY,
    AuditChain,
)
from core_system_check.workflow.confirm import latest_confirmation, require_confirmed
from core_system_check.workflow.errors import (
    E_STATE_TRANSITION_REJECTED,
    E_WRITEBACK_DEGRADED_BLOCKED,
    E_WRITEBACK_EXHAUSTED,
    E_WRITEBACK_HTTP_422,
    E_WRITEBACK_HTTP_4XX,
    E_WRITEBACK_HTTP_5XX,
    E_WRITEBACK_NOT_CONFIGURED,
    E_WRITEBACK_TIMEOUT,
    WorkflowError,
)
from core_system_check.workflow.states import ACTION_SUBMIT, BatchStateMachine

#: spec §2④ 写回接口路径（质控台账）。
QC_BATCHES_PATH = "/api/v1/core-system-check-batches"

#: 规格硬上限：写回退避 ≤2 次（配置更大也截断，与 semantics 网关同口径）。
MAX_RETRIES_CAP = 2
DEFAULT_MAX_RETRIES = 2
#: 退避基数（毫秒级可注入）：delay_n = base * 2**(n-1)。
DEFAULT_BACKOFF_BASE_MS = 50
DEFAULT_TIMEOUT_SECONDS = 10.0

#: 整改草稿提供者契约：``draft_provider(rows) -> drafts``。
#: 生产实现由 reporting/drafts.py 提供（并行代理），本模块只认签名不 import。
DraftProvider = Callable[[Sequence[VerdictRow]], Iterable[Mapping[str, Any]]]


# ---------------------------------------------------------------------------
# 出站客户端（薄协议边界：一次 POST；重试策略在 writeback_batch）
# ---------------------------------------------------------------------------


class QcLedgerClient:
    """质控台账出站客户端。

    凭据位注入优先，其次环境变量（``QC_BASE_URL`` / ``QC_API_TOKEN``，
    config.py 读，缺失不抛——发请求时才报 ``E_WRITEBACK_NOT_CONFIGURED``）。
    ``transport`` 可注入 httpx transport（生产真实协议边界；
    ``MockTransport`` 仅测试数据层）。
    """

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        transport: Optional[httpx.BaseTransport] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._base_url = (
            base_url if base_url is not None else config.qc_base_url() or ""
        ).rstrip("/")
        self._token = token if token is not None else config.qc_api_token()
        self._transport = transport
        self._timeout = timeout
        self._client: Optional[httpx.Client] = None

    @property
    def configured(self) -> bool:
        return bool(self._base_url and self._token)

    @property
    def missing_config_keys(self) -> tuple[str, ...]:
        missing = []
        if not self._base_url:
            missing.append("QC_BASE_URL")
        if not self._token:
            missing.append("QC_API_TOKEN")
        return tuple(missing)

    def redact(self, text: str) -> str:
        """错误文本脱敏：环境变量敏感值 + **本客户端注入的令牌**一并剥离。

        测试 / 部署可能把令牌直接注入构造器（不经环境变量），此时
        :func:`core_system_check.config.redact` 看不到它——写回路径的异常
        文本可能携带响应片段，令牌明文一律不得回显。
        """
        return config.redact(text, self._token)

    def post(self, path: str, body: Mapping[str, Any], idempotency_key: str) -> httpx.Response:
        """发一次 POST（不含重试）。未配置凭据位 → 不发任何请求直接拒。"""
        if not self.configured:
            raise WorkflowError(
                E_WRITEBACK_NOT_CONFIGURED,
                "缺失配置项：" + "、".join(self.missing_config_keys),
            )
        url = f"{self._base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Idempotency-Key": idempotency_key,
            "Content-Type": "application/json",
        }
        return self._client_or_none().post(url, json=dict(body), headers=headers)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def _client_or_none(self) -> httpx.Client:
        if self._client is None:
            kwargs: dict[str, Any] = {"timeout": self._timeout}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._client = httpx.Client(**kwargs)
        return self._client


def writeback_idempotency_key(ward_code: str, period: str, rule_set_version: str) -> str:
    """写回幂等键 = sha256(病区|期间|规则集版本)——与 ``batch_ref`` 同值同形。

    口径版本变化 → 键变化 → 台账侧视作新批次（clauses/version.py 同一口径）。
    """
    return hashlib.sha256(
        f"{ward_code}|{period}|{rule_set_version}".encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# body 组装（字段与 spec §2④ 一致）
# ---------------------------------------------------------------------------


def rule_hit_of(row: VerdictRow) -> dict:
    """一条已确认判定行 → 台账 ``rule_hits[]`` 条目。"""
    return {
        "clause_code": row.clause_code,
        "staff_id": row.staff_id,
        "staff_name": row.staff_name,
        "day": "" if row.day is None else row.day.isoformat(),
        "is_workday": None if row.is_workday is None else bool(row.is_workday),
        "verdict": row.verdict,
        "reason_code": row.reason_code,
        "observed_count": row.observed_count,
        "threshold": row.threshold,
        "fixability": row.fixability,
        "basis_doc": row.basis_doc,
        "basis_no": row.basis_no,
        "basis_clause": row.basis_clause,
        "basis_text": row.basis_text,
        "rule_set_version": row.rule_set_version,
        "subject_id": row.subject_id,
        "subject_type": row.subject_type,
    }


def evidence_of(row: VerdictRow) -> list[dict]:
    """一条判定行的证据行 → 台账 ``evidence[]`` 条目（可回指出事那天原文）。"""
    return [
        {
            "clause_code": row.clause_code,
            "source_file": item.source_file,
            "line_no": item.line_no,
            "text": item.text,
            "record_id": item.record_id,
        }
        for item in row.evidence
    ]


def build_writeback_body(
    batch: BatchRecord,
    rows: Sequence[VerdictRow],
    *,
    rectification_drafts: Iterable[Mapping[str, Any]] = (),
    confirmed_by: str = "",
    confirmed_at: str = "",
) -> dict:
    """写回 body：字段与 spec §2④ 逐项一致（九个顶层键，不多不少）。"""
    return {
        "batch_ref": batch.batch_ref,
        "ward_code": batch.ward_code,
        "period": batch.period,
        "rule_set_version": batch.rule_set_version,
        "rule_hits": [rule_hit_of(row) for row in rows],
        "evidence": [item for row in rows for item in evidence_of(row)],
        "rectification_drafts": [dict(item) for item in rectification_drafts],
        "confirmed_by": confirmed_by,
        "confirmed_at": confirmed_at,
    }


# ---------------------------------------------------------------------------
# 发送循环（退避 ≤2 次；409 幂等命中按成功处理）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _AttemptFailure:
    retryable: bool
    error_code: str
    detail: str
    http_status: Optional[int] = None
    invalid_fields: tuple[str, ...] = ()


def _safe_json(response: httpx.Response) -> dict:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {"result": payload}


def _extract_invalid_fields(response: httpx.Response) -> tuple[str, ...]:
    """422 响应的不合规字段清单（台账侧字段名约定；解析失败不猜，空清单）。"""
    payload = _safe_json(response)
    for key in ("invalid_fields", "fields", "errors"):
        value = payload.get(key)
        if isinstance(value, list):
            return tuple(str(item) for item in value)
        if isinstance(value, str):
            return (value,)
    return ()


def _send_with_retry(
    client: QcLedgerClient,
    path: str,
    body: Mapping[str, Any],
    idempotency_key: str,
    *,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_base_ms: int = DEFAULT_BACKOFF_BASE_MS,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Optional[Callable[[int, _AttemptFailure, int], None]] = None,
) -> tuple[Optional[httpx.Response], Optional[_AttemptFailure], int, tuple[int, ...]]:
    """发送并执行退避策略。返回 ``(响应, 终态失败, 尝试次数, 退避毫秒表)``。

    成功（2xx 或 409 幂等命中）响应非 None；可重试失败（5xx / 超时 / 建连
    失败）退避 ``base * 2**(n-1)`` 毫秒后重发，至多 ``max_retries`` 次
    （规格硬上限 2）；422 与其余 4xx 不重试。``on_retry`` 在每次退避前回调
    （写回重试审计用）。
    """
    max_retries = max(0, min(int(max_retries), MAX_RETRIES_CAP))
    delays_ms: list[int] = []
    attempts = 0
    while True:
        attempts += 1
        failure: Optional[_AttemptFailure] = None
        response: Optional[httpx.Response] = None
        try:
            response = client.post(path, body, idempotency_key)
        except httpx.TimeoutException as exc:
            failure = _AttemptFailure(
                True, E_WRITEBACK_TIMEOUT, client.redact(f"写回请求超时：{exc}")
            )
        except httpx.HTTPError as exc:
            # 建连失败 / 网络错误：与 semantics 网关同策略归可重试类。
            failure = _AttemptFailure(
                True, "E_NET_UNREACHABLE", client.redact(f"连不上质控台账：{exc}")
            )
        else:
            status = response.status_code
            if status == 409 or 200 <= status < 300:
                return response, None, attempts, tuple(delays_ms)
            if status == 422:
                invalid = _extract_invalid_fields(response)
                failure = _AttemptFailure(
                    False,
                    E_WRITEBACK_HTTP_422,
                    f"台账返回 422：字段不合规{('：' + '、'.join(invalid)) if invalid else ''}",
                    http_status=status,
                    invalid_fields=invalid,
                )
            elif status in (401, 403):
                failure = _AttemptFailure(
                    False,
                    f"E_HTTP_{status}",
                    client.redact(f"台账返回 {status}：凭据位未配或令牌失效 / 无写回权限"),
                    http_status=status,
                )
            elif 400 <= status < 500:
                failure = _AttemptFailure(
                    False,
                    E_WRITEBACK_HTTP_4XX,
                    client.redact(f"台账返回 {status}：请求被拒（不重试）"),
                    http_status=status,
                )
            elif status >= 500:
                failure = _AttemptFailure(
                    True,
                    E_WRITEBACK_HTTP_5XX,
                    f"台账返回 {status}：服务端内部错误",
                    http_status=status,
                )
            else:
                failure = _AttemptFailure(
                    False,
                    "E_HTTP_BAD_STATUS",
                    f"台账返回未列于失败路径表的状态码 {status}",
                    http_status=status,
                )

        if not failure.retryable or attempts > max_retries:
            return None, failure, attempts, tuple(delays_ms)
        delay_ms = int(backoff_base_ms * (2 ** (attempts - 1)))
        delays_ms.append(delay_ms)
        if on_retry is not None:
            on_retry(attempts, failure, delay_ms)
        sleep(delay_ms / 1000.0)


# ---------------------------------------------------------------------------
# 结果对象
# ---------------------------------------------------------------------------


@dataclass
class WritebackOutcome:
    """一次写回的结果（协议层失败不抛异常，进结果对象 / 错误清单）。"""

    batch_ref: str
    ok: bool
    #: 409 幂等命中：台账侧已存在同一幂等键，返回的是首次结果。
    duplicate: bool = False
    #: 可重试失败退避超次：已置 pending_writeback 标记位。
    pending: bool = False
    error_code: str = ""
    detail: str = ""
    #: 422 的不合规字段清单。
    invalid_fields: tuple[str, ...] = ()
    attempts: int = 0
    backoff_schedule_ms: tuple[int, ...] = ()
    #: 台账侧响应体（首次结果 / 409 回放的首次结果）。
    ledger_result: Optional[dict] = None


@dataclass
class ReplayReport:
    """一次 ``replay_pending`` 的重放报告（托盘 / CLI 消费）。"""

    attempted: int = 0
    succeeded: int = 0
    still_pending: int = 0
    rejected: int = 0
    details: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 写回入口
# ---------------------------------------------------------------------------


def writeback_batch(
    conn,
    batch_ref: str,
    *,
    client: Optional[QcLedgerClient] = None,
    draft_provider: Optional[DraftProvider] = None,
    actor: str = "system",
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_base_ms: int = DEFAULT_BACKOFF_BASE_MS,
    sleep: Callable[[float], None] = time.sleep,
    replay: bool = False,
    commit: bool = True,
) -> WritebackOutcome:
    """把一个批次的已确认判定行幂等写回质控台账。

    前置（抛 :class:`WorkflowError`，不发任何请求）：批次存在；非降级批；
    状态为「待科室确认」（或「已提交」的幂等重复提交）；**全部判定行有
    有效确认记录**（403 语义拒写）且快照未失效。

    成功后：批次「待科室确认」→「已提交」（状态机 + 审计）；重放成功清
    ``pending_writeback`` 标记。失败：422 / 4xx 进错误清单不置标记；
    5xx / 超时 / 建连失败退避 ≤2 次，超次置 ``pending_writeback``。
    """
    machine = BatchStateMachine(conn)
    audit = machine.audit_chain
    record = machine.record_of(batch_ref)
    if record.degraded:
        raise WorkflowError(
            E_WRITEBACK_DEGRADED_BLOCKED,
            f"批次 {batch_ref} 为降级批：不推进状态、不触发写回（spec §9）",
        )
    if record.state not in (STATE_PENDING_CONFIRM, STATE_SUBMITTED):
        raise WorkflowError(
            E_STATE_TRANSITION_REJECTED,
            f"写回只适用于「待科室确认」（或「已提交」的幂等重复）批次，当前状态「{record.state}」",
        )
    rows = VerdictRepository(conn).list_for_batch(batch_ref)
    if not rows:
        raise ValueError(f"批次 {batch_ref} 没有判定行，无可写回内容")

    # 确认闸（服务端强制，不靠调用方自觉）：缺确认 → 403 语义拒写。
    confirmations = require_confirmed(conn, batch_ref, rows)
    latest = latest_confirmation(confirmations)
    drafts = list(draft_provider(rows)) if draft_provider is not None else []
    body = build_writeback_body(
        record,
        rows,
        rectification_drafts=drafts,
        confirmed_by=latest.confirmed_by if latest is not None else "",
        confirmed_at=latest.confirmed_at if latest is not None else "",
    )
    idempotency_key = record.batch_ref  # 与 writeback_idempotency_key 同值（同一哈希材料）

    send_client = client if client is not None else QcLedgerClient()

    def _on_retry(attempt: int, failure: _AttemptFailure, delay_ms: int) -> None:
        audit.record(
            EVENT_WRITEBACK_RETRY,
            {
                "attempt": attempt,
                "error_code": failure.error_code,
                "detail": failure.detail,
                "http_status": failure.http_status,
                "backoff_ms": delay_ms,
                "idempotency_key": idempotency_key,
                "replay": replay,
            },
            batch_ref=batch_ref,
            actor=actor,
        )
        conn.commit()  # 每次退避重试各自可审计（持久）

    response, failure, attempts, delays = _send_with_retry(
        send_client,
        QC_BATCHES_PATH,
        body,
        idempotency_key,
        max_retries=max_retries,
        backoff_base_ms=backoff_base_ms,
        sleep=sleep,
        on_retry=_on_retry,
    )

    if response is not None:
        duplicate = response.status_code == 409
        audit.record(
            EVENT_WRITEBACK,
            {
                "ok": True,
                "duplicate": duplicate,
                "http_status": response.status_code,
                "attempts": attempts,
                "backoff_schedule_ms": list(delays),
                "rule_hits": len(body["rule_hits"]),
                "evidence_items": len(body["evidence"]),
                "rectification_drafts": len(body["rectification_drafts"]),
                "idempotency_key": idempotency_key,
                "replay": replay,
            },
            batch_ref=batch_ref,
            actor=actor,
        )
        # 确认且写回成功 → 待科室确认 → 已提交（幂等：已提交态不重复跃迁）。
        if record.state == STATE_PENDING_CONFIRM:
            machine.advance(
                batch_ref,
                ACTION_SUBMIT,
                actor=actor,
                detail="已确认判定行写回质控台账成功",
                commit=False,
            )
        # 重放成功 → 清 pending_writeback 标记（结论早已落库，标记只是队列位）。
        if record.pending_writeback:
            machine.set_flags(batch_ref, pending_writeback=False, commit=False)
        conn.commit()
        return WritebackOutcome(
            batch_ref=batch_ref,
            ok=True,
            duplicate=duplicate,
            attempts=attempts,
            backoff_schedule_ms=delays,
            ledger_result=_safe_json(response),
        )

    # 终态失败：可重试类超次 → 错误码归一为 E_WRITEBACK_EXHAUSTED 并置标记位；
    # 422 / 4xx 不置标记（内容 / 授权问题，修正后重提，不占待写回队列）。
    error_code = failure.error_code
    if failure.retryable and attempts > min(max_retries, MAX_RETRIES_CAP):
        error_code = E_WRITEBACK_EXHAUSTED
        detail = f"{failure.error_code} {failure.detail}（退避超次，已置 pending_writeback）"
    else:
        detail = failure.detail
    audit.record(
        EVENT_WRITEBACK_FAILED,
        {
            "ok": False,
            "error_code": error_code,
            "underlying_error_code": failure.error_code,
            "detail": detail,
            "http_status": failure.http_status,
            "invalid_fields": list(failure.invalid_fields),
            "attempts": attempts,
            "backoff_schedule_ms": list(delays),
            "pending_writeback": failure.retryable,
            "idempotency_key": idempotency_key,
            "replay": replay,
        },
        batch_ref=batch_ref,
        actor=actor,
    )
    if failure.retryable:
        if record.state == STATE_PENDING_CONFIRM:
            machine.hold_for_writeback(batch_ref, actor=actor)
        else:
            machine.set_flags(batch_ref, pending_writeback=True, actor=actor)
    conn.commit()
    return WritebackOutcome(
        batch_ref=batch_ref,
        ok=False,
        pending=failure.retryable,
        error_code=error_code,
        detail=detail,
        invalid_fields=failure.invalid_fields,
        attempts=attempts,
        backoff_schedule_ms=delays,
    )


# ---------------------------------------------------------------------------
# 待写回队列：计数查询（托盘可见）与重放
# ---------------------------------------------------------------------------


def pending_writeback_count(conn) -> int:
    """待写回批次数（托盘徽标计数查询；数据侧可见性落点）。"""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM batches WHERE pending_writeback = 1"
    ).fetchone()
    return int(row["n"])


def replay_pending(
    conn,
    *,
    client: Optional[QcLedgerClient] = None,
    draft_provider: Optional[DraftProvider] = None,
    actor: str = "system",
    **send_kwargs: Any,
) -> ReplayReport:
    """失败队列重放：对 ``pending_writeback`` 批次重新走写回（成功则清标记）。

    确认闸同样生效——重放时确认已被撤回 / 快照已失效的批次**拒发且保留
    标记**（落 ``writeback_failed`` 审计行），其余批次照常重试。单个批次
    的失败不炸整个队列，结果进 :class:`ReplayReport`。
    """
    report = ReplayReport()
    audit = AuditChain(conn)
    pending_records = [
        record for record in BatchRepository(conn).list_all() if record.pending_writeback
    ]
    for record in pending_records:
        report.attempted += 1
        try:
            outcome = writeback_batch(
                conn,
                record.batch_ref,
                client=client,
                draft_provider=draft_provider,
                actor=actor,
                replay=True,
                **send_kwargs,
            )
        except WorkflowError as exc:
            report.rejected += 1
            audit.record(
                EVENT_WRITEBACK_FAILED,
                {
                    "ok": False,
                    "error_code": exc.code,
                    "detail": exc.detail,
                    "replay": True,
                    "pending_writeback_kept": True,
                },
                batch_ref=record.batch_ref,
                actor=actor,
            )
            conn.commit()
            report.details.append(
                {
                    "batch_ref": record.batch_ref,
                    "ok": False,
                    "error_code": exc.code,
                    "detail": exc.detail,
                }
            )
            continue
        still = BatchRepository(conn).get(record.batch_ref)
        if outcome.ok:
            report.succeeded += 1
        elif still is not None and still.pending_writeback:
            report.still_pending += 1
        report.details.append(
            {
                "batch_ref": record.batch_ref,
                "ok": outcome.ok,
                "duplicate": outcome.duplicate,
                "pending": outcome.pending,
                "error_code": outcome.error_code,
                "detail": outcome.detail,
                "attempts": outcome.attempts,
            }
        )
    return report


__all__ = [
    "DEFAULT_BACKOFF_BASE_MS",
    "DEFAULT_MAX_RETRIES",
    "MAX_RETRIES_CAP",
    "QC_BATCHES_PATH",
    "DraftProvider",
    "QcLedgerClient",
    "ReplayReport",
    "WritebackOutcome",
    "build_writeback_body",
    "evidence_of",
    "pending_writeback_count",
    "replay_pending",
    "rule_hit_of",
    "writeback_batch",
    "writeback_idempotency_key",
]
