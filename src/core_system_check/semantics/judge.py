"""语义判定侧：提示词编排 + 逐条调用 + 输出校验 + 审计元数据（任务 36 / 39）。

网关（gateway.py）不含判定逻辑；本模块是「决定问模型什么、怎么接答案」的
唯一位置。模型只占 CS-R14 一席（spec §9）：判定「这条记录算不算一次符合
制度定义的行为」，**必须给出依据原句 + 置信度 + 拒判**；输入不足或记录
类型不符时判「待人工」，不猜。

**engine 侧注入点签名（主代理协调用）**::

    judge_record(clause, record, *, gateway) -> SemanticOutcome
    judge_records(clause, records, *, gateway) -> list[SemanticOutcome]

* ``clause``：``Clause``（clauses/catalog.py）或 ``{"clause_code", "clause_text"}`` 字典；
* ``record``：``{"record_text": str, "record_meta": dict, "roster_hint": str | None,
  "record_id": str(可选)}``；
* ``gateway``：:class:`ModelGateway`（依赖注入；测试注入 MockTransport 的实例）；
* 失败**不抛异常**，返回 ``ok=False`` 的 :class:`SemanticOutcome`（错误码 +
  原样保留的失败原因 + 审计元数据），由降级层（degrade.py）统一处置。

人工责任边界（spec §9）：模型结论一律「待人工确认」
（``manual_confirmation_required`` 恒为 True），不得自动推进批次状态、
不得自动写回、不得自动生成「不达标」定性结论之外的处置；不输出诊断与
治疗建议。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Union

from core_system_check.semantics import audit as audit_mod
from core_system_check.semantics.errors import (
    E_MODEL_EMPTY_RESPONSE,
    E_MODEL_SCHEMA_INVALID,
    SemanticError,
)
from core_system_check.semantics.gateway import (
    JSON_OBJECT_RESPONSE_FORMAT,
    ModelGateway,
)
from core_system_check.semantics.schema import (
    parse_model_content,
    validate_semantic_input,
    validate_semantic_output,
)

ClauseLike = Union[Any, dict]

#: 系统提示词：只判定、只输出 JSON、不补全、不给诊疗建议（任务 36 步骤 2）。
SYSTEM_PROMPT = (
    "你是核心制度执行核查系统的语义判定协办模块。你只做一件事：判定给定的一条执行记录"
    "是否构成符合条款定义的行为。"
    "只输出一个 JSON 对象，字段为 verdict / evidence_span / confidence / reason_code。"
    "verdict 只能是「达标」「不达标」「待人工」之一；"
    "证据不足、记录类型不符或无法确认时判「待人工」，不得猜测。"
    "不得补全输入中没有的信息，不得输出诊断与治疗建议，不得输出 JSON 之外的任何内容。"
)


@dataclass(frozen=True)
class SemanticOutcome:
    """一条记录的语义判定结果（成功或终态失败都落在这个结构里）。"""

    clause_code: str
    record_id: str
    ok: bool
    verdict: Optional[str]          # 达标 / 不达标 / 待人工（仅 ok=True）
    evidence_span: Optional[str]    # 记录原文中的依据句（仅 ok=True）
    confidence: Optional[float]     # 0–1（仅 ok=True）
    reason_code: Optional[str]      # 判定原因码（仅 ok=True）
    error_code: Optional[str]       # 终态失败错误码（仅 ok=False）
    error_detail: str               # 失败原因原样保留（不猜不补全）
    audit: dict                     # 可审计调用元数据（不含记录正文）
    #: spec §9 人工责任边界：模型结论一律待人工确认，不得自动写回。
    manual_confirmation_required: bool = True

    @property
    def needs_manual(self) -> bool:
        """该结果是否需要人工：失败、待人工、或模型结论待确认 —— 都要。"""
        return (not self.ok) or self.verdict == "待人工" or self.manual_confirmation_required


def _clause_fields(clause: ClauseLike) -> tuple[str, str]:
    """从 Clause 对象或字典取 (clause_code, clause_text)。"""
    if isinstance(clause, dict):
        code = str(clause.get("clause_code", "")).strip()
        text = str(clause.get("clause_text", "")).strip()
    else:
        code = str(getattr(clause, "clause_code", "")).strip()
        text = str(getattr(clause, "clause_text", "")).strip()
    return code, text


def build_semantic_input(clause: ClauseLike, record: dict) -> dict:
    """组装结构化输入 ``{clause_code, clause_text, record_text, record_meta, roster_hint}``。"""
    code, text = _clause_fields(clause)
    return {
        "clause_code": code,
        "clause_text": text,
        "record_text": str(record.get("record_text", "")),
        "record_meta": dict(record.get("record_meta") or {}),
        "roster_hint": record.get("roster_hint"),
    }


def build_messages(input_payload: dict) -> list[dict]:
    """逐条调用的消息体：条款判定定义原文 + 该条记录（不整批拼入）。"""
    meta = json.dumps(input_payload["record_meta"], ensure_ascii=False, sort_keys=True)
    roster = input_payload.get("roster_hint") or "无"
    user = (
        "【条款判定定义原文】\n"
        f"条款 {input_payload['clause_code']}：{input_payload['clause_text']}\n\n"
        "【待判定记录（仅这一条）】\n"
        f"{input_payload['record_text']}\n\n"
        f"【记录元数据】\n{meta}\n\n"
        f"【排班提示】\n{roster}\n\n"
        "只判定该记录是否构成符合制度定义的行为，输出 JSON："
        '{"verdict": "达标|不达标|待人工", "evidence_span": "记录原文中的依据句", '
        '"confidence": 0到1的数, "reason_code": "简短原因码"}。'
        "不得补全、不得给诊疗建议。"
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def _failure_outcome(
    clause_code: str,
    record_id: str,
    error: SemanticError,
    *,
    input_payload: dict,
    messages: Any,
    model: str,
    base_url: str,
    latency_ms: float,
    retry_count: int,
    backoff_schedule: tuple[float, ...] = (),
) -> SemanticOutcome:
    return SemanticOutcome(
        clause_code=clause_code,
        record_id=record_id,
        ok=False,
        verdict=None,
        evidence_span=None,
        confidence=None,
        reason_code=None,
        error_code=error.code,
        error_detail=error.detail or error.code,
        audit=audit_mod.build_audit_metadata(
            model=model,
            base_url=base_url,
            messages=messages,
            input_payload=input_payload,
            latency_ms=latency_ms,
            retry_count=retry_count,
            result_status=audit_mod.ERROR_CODE_TO_STATUS.get(error.code, "failed"),
            backoff_schedule=backoff_schedule,
            extra={"error_code": error.code},
        ),
    )


def judge_record(clause: ClauseLike, record: dict, *, gateway: ModelGateway) -> SemanticOutcome:
    """**逐条调用入口**：一条记录一次请求，携带该条款的判定定义原文。

    失败不抛异常：网关 / schema / 空返回的终态失败都落成 ``ok=False`` 的
    :class:`SemanticOutcome`（错误码 + 原样失败原因 + 审计元数据）。
    """
    clause_code, _ = _clause_fields(clause)
    record_id = str(record.get("record_id", "") or "")
    input_payload = build_semantic_input(clause, record)

    # 输入侧防御校验（输入由本模块组装，仍过一遍 schema：坏输入不进提示词）。
    input_errors = validate_semantic_input(input_payload)
    if input_errors:
        error = SemanticError(E_MODEL_SCHEMA_INVALID, "；".join(input_errors))
        return _failure_outcome(
            clause_code, record_id, error,
            input_payload=input_payload, messages=[], model=gateway.model or "",
            base_url=gateway.base_url or "", latency_ms=0.0, retry_count=0,
        )

    messages = build_messages(input_payload)
    started = time.perf_counter()
    try:
        response = gateway.chat(messages, response_format=JSON_OBJECT_RESPONSE_FORMAT)
    except SemanticError as exc:
        return _failure_outcome(
            clause_code, record_id, exc,
            input_payload=input_payload, messages=messages, model=gateway.model or "",
            base_url=gateway.base_url or "",
            latency_ms=exc.latency_ms or (time.perf_counter() - started) * 1000.0,
            retry_count=exc.retry_count,
            backoff_schedule=exc.backoff_schedule,
        )
    latency_ms = (time.perf_counter() - started) * 1000.0

    # 输出校验：schema 不符即判失败，不猜、不补全、不接受自由文本。
    payload, parse_error = parse_model_content(response.content)
    if parse_error:
        error_code = E_MODEL_EMPTY_RESPONSE if not response.content.strip() else E_MODEL_SCHEMA_INVALID
        error = SemanticError(error_code, parse_error)
        return _failure_outcome(
            clause_code, record_id, error,
            input_payload=input_payload, messages=messages, model=gateway.model or "",
            base_url=gateway.base_url or "", latency_ms=latency_ms,
            retry_count=response.retry_count, backoff_schedule=response.backoff_schedule,
        )
    assert payload is not None
    output_errors = validate_semantic_output(payload)
    if output_errors:
        error = SemanticError(E_MODEL_SCHEMA_INVALID, "；".join(output_errors))
        return _failure_outcome(
            clause_code, record_id, error,
            input_payload=input_payload, messages=messages, model=gateway.model or "",
            base_url=gateway.base_url or "", latency_ms=latency_ms,
            retry_count=response.retry_count, backoff_schedule=response.backoff_schedule,
        )

    return SemanticOutcome(
        clause_code=clause_code,
        record_id=record_id,
        ok=True,
        verdict=payload["verdict"],
        evidence_span=payload["evidence_span"],
        confidence=float(payload["confidence"]),
        reason_code=payload["reason_code"],
        error_code=None,
        error_detail="",
        audit=audit_mod.build_audit_metadata(
            model=gateway.model or "",
            base_url=gateway.base_url or "",
            messages=messages,
            input_payload=input_payload,
            latency_ms=latency_ms,
            retry_count=response.retry_count,
            result_status=audit_mod.STATUS_OK,
            backoff_schedule=response.backoff_schedule,
            extra={
                "response_id": response.response_id,
                "finish_reason": response.finish_reason,
                "usage": response.usage,
            },
        ),
    )


def judge_records(
    clause: ClauseLike,
    records: Iterable[dict],
    *,
    gateway: ModelGateway,
) -> list[SemanticOutcome]:
    """一批记录 → **逐条**调用（N 条记录 = N 次 HTTP 请求，不整批拼入）。

    顺序执行：语义通道是低频批处理（每批几十条），串行即可满足吞吐，
    且保证请求日志与记录的对应关系可逐条核对。
    """
    return [judge_record(clause, record, gateway=gateway) for record in records]