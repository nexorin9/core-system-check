"""任务 36：结构化输入 / 输出 JSON Schema + 逐条调用（不整批拼入）。

断言重点：

* 合法响应被接受并映射为结构化结果；
* 缺字段 / 多字段 / 类型不符 / 枚举外取值 / 空返回分别落入失败分支
  （各自错误码），**不做字段补全、不做类型猜测、不接受自由文本**，
  失败原因原样保留在返回结构体里；
* 逐条调用：N 条记录 → N 次 HTTP 请求，请求日志可核实逐条性，
  任何一次请求都不得拼入第二条记录的正文。
"""

from __future__ import annotations

import json
from typing import Callable

import httpx
import pytest

from core_system_check.semantics import (
    E_MODEL_EMPTY_RESPONSE,
    E_MODEL_SCHEMA_INVALID,
    ModelGateway,
    SemanticOutcome,
    judge_record,
    judge_records,
    parse_model_content,
    validate_semantic_input,
    validate_semantic_output,
)
from core_system_check.semantics.schema import MODEL_VERDICTS

CS_R14_CLAUSE = {
    "clause_code": "CS-R14",
    "clause_text": (
        "由不同级别的医师以查房的形式实施患者评估、制定与调整诊疗方案、"
        "观察诊疗效果等医疗活动的制度"
    ),
}


def make_record(record_id: str, text: str) -> dict:
    return {
        "record_id": record_id,
        "record_text": text,
        "record_meta": {"record_type": "查房", "occurred_at": "2026-04-01 08:35"},
        "roster_hint": None,
    }


def make_counting_transport(handler: Callable[[httpx.Request], httpx.Response]):
    calls: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    return httpx.MockTransport(wrapped), calls


def chat_response(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-schema-test",
            "model": "test-model",
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        },
    )


def make_gateway(content: str | Callable[[httpx.Request], str]):
    def handler(request: httpx.Request) -> httpx.Response:
        return chat_response(content(request) if callable(content) else content)

    transport, calls = make_counting_transport(handler)
    gateway = ModelGateway(
        base_url="https://model.test/v1",
        api_key="sk-schema-test",
        model="schema-test-model",
        transport=transport,
        backoff_base=0.0,
        sleep=lambda _seconds: None,
    )
    return gateway, calls


VALID_INPUT = {
    "clause_code": "CS-R14",
    "clause_text": "由不同级别的医师以查房的形式实施患者评估……",
    "record_text": "查房：本例以查房的形式实施患者评估。",
    "record_meta": {"record_type": "查房"},
    "roster_hint": None,
}

VALID_OUTPUT = {
    "verdict": "达标",
    "evidence_span": "以查房的形式实施患者评估",
    "confidence": 0.91,
    "reason_code": "定义相符",
}


# ---------------------------------------------------------------------------
# 输入 schema 校验
# ---------------------------------------------------------------------------


def test_input_schema_accepts_valid():
    assert validate_semantic_input(VALID_INPUT) == []


def test_input_schema_rejects_missing_field():
    payload = dict(VALID_INPUT)
    payload.pop("record_text")
    errors = validate_semantic_input(payload)
    assert any("缺字段" in item and "record_text" in item for item in errors)


def test_input_schema_rejects_extra_field():
    payload = dict(VALID_INPUT, surprise="多出来的字段")
    errors = validate_semantic_input(payload)
    assert any("多字段" in item and "surprise" in item for item in errors)


def test_input_schema_rejects_type_mismatch():
    payload = dict(VALID_INPUT, record_meta="不是对象", clause_code=14)
    errors = validate_semantic_input(payload)
    assert any("类型不符" in item and "record_meta" in item for item in errors)
    assert any("类型不符" in item and "clause_code" in item for item in errors)


def test_input_schema_rejects_non_dict():
    assert validate_semantic_input(["不是对象"]) != []


# ---------------------------------------------------------------------------
# 输出 schema 校验
# ---------------------------------------------------------------------------


def test_output_schema_accepts_valid():
    assert validate_semantic_output(VALID_OUTPUT) == []
    assert set(MODEL_VERDICTS) == {"达标", "不达标", "待人工"}


def test_output_schema_rejects_missing_field():
    payload = dict(VALID_OUTPUT)
    payload.pop("confidence")
    errors = validate_semantic_output(payload)
    assert any("缺字段" in item and "confidence" in item for item in errors)


def test_output_schema_rejects_extra_field():
    payload = dict(VALID_OUTPUT, treatment_advice="建议改用……")
    errors = validate_semantic_output(payload)
    assert any("多字段" in item and "treatment_advice" in item for item in errors)


def test_output_schema_rejects_type_mismatch():
    payload = dict(VALID_OUTPUT, confidence="0.91", verdict=1)
    errors = validate_semantic_output(payload)
    assert any("类型不符" in item and "confidence" in item for item in errors)
    assert any("类型不符" in item and "verdict" in item for item in errors)


def test_output_schema_rejects_bool_confidence():
    """bool 是 int 的子类，但置信度不是布尔：类型不符。"""
    payload = dict(VALID_OUTPUT, confidence=True)
    errors = validate_semantic_output(payload)
    assert any("类型不符" in item for item in errors)


def test_output_schema_rejects_enum_out_of_range():
    """「本期豁免」是批次层概念，模型不得输出；枚举外取值即失败。"""
    for bad in ("本期豁免", "通过", "合格", "PASS"):
        payload = dict(VALID_OUTPUT, verdict=bad)
        errors = validate_semantic_output(payload)
        assert any("枚举外取值" in item for item in errors), bad


def test_output_schema_rejects_confidence_out_of_range():
    for bad in (-0.1, 1.5):
        payload = dict(VALID_OUTPUT, confidence=bad)
        errors = validate_semantic_output(payload)
        assert any("数值越界" in item for item in errors), bad


def test_output_schema_requires_evidence_for_decisive_verdict():
    payload = dict(VALID_OUTPUT, evidence_span="  ")
    errors = validate_semantic_output(payload)
    assert any("evidence_span" in item for item in errors)
    # 待人工允许空证据（输入不足本就无原文可指）
    assert validate_semantic_output(dict(payload, verdict="待人工")) == []


def test_parse_model_content_rejects_free_text():
    payload, error = parse_model_content("这条记录看起来符合查房定义，达标。")
    assert payload is None
    assert "不是合法 JSON" in error


def test_parse_model_content_rejects_empty():
    payload, error = parse_model_content("   ")
    assert payload is None
    assert error


# ---------------------------------------------------------------------------
# judge_record：合法响应映射 + 四类失败分支
# ---------------------------------------------------------------------------


def test_judge_record_accepts_valid_response():
    gateway, calls = make_gateway(json.dumps(VALID_OUTPUT, ensure_ascii=False))
    outcome = judge_record(CS_R14_CLAUSE, make_record("R1", "查房：本例以查房的形式实施患者评估。"), gateway=gateway)
    assert outcome.ok is True
    assert outcome.verdict == "达标"
    assert outcome.evidence_span == "以查房的形式实施患者评估"
    assert outcome.confidence == pytest.approx(0.91)
    assert outcome.reason_code == "定义相符"
    assert outcome.error_code is None
    assert outcome.manual_confirmation_required is True, "模型结论一律待人工确认"
    assert outcome.audit["result_status"] == "ok"
    assert len(calls) == 1


def test_judge_record_free_text_fails_without_completion():
    """自由文本：schema 不符即判失败，不猜不补全，失败原因原样保留。"""
    gateway, calls = make_gateway("这条记录符合查房定义，我觉得算达标。")
    outcome = judge_record(CS_R14_CLAUSE, make_record("R1", "查房记录"), gateway=gateway)
    assert outcome.ok is False
    assert outcome.error_code == E_MODEL_SCHEMA_INVALID
    assert outcome.verdict is None, "失败分支不得产出任何结论"
    assert outcome.evidence_span is None
    assert "不是合法 JSON" in outcome.error_detail
    assert len(calls) == 1, "schema 不符不重试"


def test_judge_record_missing_field_fails():
    payload = dict(VALID_OUTPUT)
    payload.pop("reason_code")
    gateway, _ = make_gateway(json.dumps(payload, ensure_ascii=False))
    outcome = judge_record(CS_R14_CLAUSE, make_record("R1", "查房记录"), gateway=gateway)
    assert outcome.ok is False
    assert outcome.error_code == E_MODEL_SCHEMA_INVALID
    assert "缺字段" in outcome.error_detail and "reason_code" in outcome.error_detail


def test_judge_record_extra_field_fails():
    payload = dict(VALID_OUTPUT, diagnosis="疑似切口感染")
    gateway, _ = make_gateway(json.dumps(payload, ensure_ascii=False))
    outcome = judge_record(CS_R14_CLAUSE, make_record("R1", "查房记录"), gateway=gateway)
    assert outcome.ok is False
    assert outcome.error_code == E_MODEL_SCHEMA_INVALID
    assert "多字段" in outcome.error_detail


def test_judge_record_type_mismatch_fails():
    payload = dict(VALID_OUTPUT, confidence="高")
    gateway, _ = make_gateway(json.dumps(payload, ensure_ascii=False))
    outcome = judge_record(CS_R14_CLAUSE, make_record("R1", "查房记录"), gateway=gateway)
    assert outcome.ok is False
    assert outcome.error_code == E_MODEL_SCHEMA_INVALID
    assert "类型不符" in outcome.error_detail


def test_judge_record_empty_response_fails_with_its_own_code():
    gateway, calls = make_gateway("")
    outcome = judge_record(CS_R14_CLAUSE, make_record("R1", "查房记录"), gateway=gateway)
    assert outcome.ok is False
    assert outcome.error_code == E_MODEL_EMPTY_RESPONSE
    assert outcome.verdict is None
    assert len(calls) == 1, "空返回不重试"


def test_judge_record_pending_manual_is_accepted():
    """「待人工」是合法输出（拒判），不是失败。"""
    payload = dict(VALID_OUTPUT, verdict="待人工", evidence_span="", reason_code="证据不足")
    gateway, _ = make_gateway(json.dumps(payload, ensure_ascii=False))
    outcome = judge_record(CS_R14_CLAUSE, make_record("R1", "已排班，待查房"), gateway=gateway)
    assert outcome.ok is True
    assert outcome.verdict == "待人工"
    assert outcome.needs_manual is True


# ---------------------------------------------------------------------------
# 逐条调用：N 条记录 → N 次请求，不整批拼入
# ---------------------------------------------------------------------------


def test_judge_records_one_request_per_record_no_batching():
    records = [
        make_record("R1", "甲记录：以查房的形式实施患者评估。"),
        make_record("R2", "乙记录：已排班，待查房。"),
        make_record("R3", "丙记录：普通会诊，应心内科请求已到床旁。"),
    ]

    def echo_verdict(request: httpx.Request) -> str:
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["messages"][1]["content"]
        # 替身按请求里出现的记录回一个确定结论，验证通道而非能力
        verdict = "达标" if "甲记录" in user_text else ("待人工" if "乙记录" in user_text else "不达标")
        return json.dumps(
            {
                "verdict": verdict,
                "evidence_span": user_text[:20],
                "confidence": 0.8,
                "reason_code": "REPLAY",
            },
            ensure_ascii=False,
        )

    gateway, calls = make_gateway(echo_verdict)
    outcomes = judge_records(CS_R14_CLAUSE, records, gateway=gateway)

    # N 条记录 → N 次 HTTP 请求
    assert len(calls) == 3
    assert len(gateway.request_log) == 3
    assert len({entry.messages_digest for entry in gateway.request_log}) == 3, "逐条性可核实"

    # 任何一次请求都不得拼入其他记录的正文（不整批塞入）
    for index, request in enumerate(calls):
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["messages"][1]["content"]
        own = records[index]["record_text"]
        assert own in user_text, "请求必须携带该条记录正文"
        for other in records:
            if other is not records[index]:
                assert other["record_text"] not in user_text, "请求不得拼入其他记录（批量拼接）"
        # 每条请求都携带该条款的判定定义原文
        assert CS_R14_CLAUSE["clause_text"] in user_text
        assert body["response_format"] == {"type": "json_object"}

    assert [outcome.verdict for outcome in outcomes] == ["达标", "待人工", "不达标"]
    assert all(outcome.record_id == record["record_id"] for outcome, record in zip(outcomes, records))