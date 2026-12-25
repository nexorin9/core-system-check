"""任务 37：六类可区分错误码 + 只对 5xx 与超时重试（≤2 次指数退避）。

断言重点：

* 六类错误各有独立错误码（连接超时 / 读超时 / HTTP 4xx / 5xx / schema 不符 /
  空返回），各码带中文处置提示；
* 5xx 注入时重试恰好 2 次后停（请求计数 = 1 + 2）；
* 4xx 注入时重试 0 次；schema 不符重试 0 次；
* 退避间隔与重试次数在调用元数据中可查（SemanticError / 审计字段）；
* 超时双档：连接超时与读超时分开配置（httpx.Timeout(connect=..., read=...)）。

连接超时重试取舍（如实记录，见 gateway.py 模块注释）：spec §9 原文
「仅 5xx 与超时可重试」，「超时」含连接 / 读两档，故连接超时同样按
≤2 次指数退避处理；非超时建连失败（ConnectError）归连接类同策略。
"""

from __future__ import annotations

import json
from typing import Callable

import httpx
import pytest

from core_system_check import errors as registry
from core_system_check.semantics import (
    E_MODEL_CONNECT_TIMEOUT,
    E_MODEL_EMPTY_RESPONSE,
    E_MODEL_HTTP_4XX,
    E_MODEL_HTTP_5XX,
    E_MODEL_READ_TIMEOUT,
    E_MODEL_SCHEMA_INVALID,
    ModelGateway,
    SemanticError,
    judge_record,
)
from core_system_check.semantics.errors import ALL_SEMANTIC_CODES, RETRYABLE_CODES

CS_R14_CLAUSE = {
    "clause_code": "CS-R14",
    "clause_text": "由不同级别的医师以查房的形式实施患者评估……的制度",
}

API_KEY_SENTINEL = "sk-super-secret-do-not-leak"


def make_counting_transport(handler: Callable[[httpx.Request], httpx.Response]):
    calls: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    return httpx.MockTransport(wrapped), calls


def make_gateway(handler: Callable[[httpx.Request], httpx.Response], *, backoff_base: float = 0.5,
                 sleep: Callable[[float], None] | None = None):
    transport, calls = make_counting_transport(handler)
    gateway = ModelGateway(
        base_url="https://model.test/v1",
        api_key=API_KEY_SENTINEL,
        model="error-test-model",
        transport=transport,
        backoff_base=backoff_base,
        sleep=sleep if sleep is not None else (lambda _seconds: None),
    )
    return gateway, calls


def messages() -> list[dict]:
    return [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]


# ---------------------------------------------------------------------------
# 六类错误码各自独立
# ---------------------------------------------------------------------------


def test_six_error_codes_registered_with_actions():
    for code in (
        E_MODEL_CONNECT_TIMEOUT,
        E_MODEL_READ_TIMEOUT,
        E_MODEL_HTTP_4XX,
        E_MODEL_HTTP_5XX,
        E_MODEL_SCHEMA_INVALID,
        E_MODEL_EMPTY_RESPONSE,
    ):
        assert code in registry.all_codes(), f"{code} 未登记"
        assert registry.meaning(code)
        assert registry.action(code), "每个错误码必须带中文处置提示"
    assert len(set(ALL_SEMANTIC_CODES)) == len(ALL_SEMANTIC_CODES), "错误码不得重复"


def test_connect_timeout_has_own_code_and_retries():
    """连接超时：独立错误码；按 spec「超时含连接/读」可重试 ≤2 次（取舍见模块注释）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("连接模型端点超时")

    gateway, calls = make_gateway(handler)
    with pytest.raises(SemanticError) as excinfo:
        gateway.chat(messages())
    assert excinfo.value.code == E_MODEL_CONNECT_TIMEOUT
    assert len(calls) == 3, "连接超时重试恰好 2 次后停（1 + 2）"
    assert excinfo.value.retry_count == 2


def test_read_timeout_has_own_code_and_retries():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("读取响应超时")

    gateway, calls = make_gateway(handler)
    with pytest.raises(SemanticError) as excinfo:
        gateway.chat(messages())
    assert excinfo.value.code == E_MODEL_READ_TIMEOUT
    assert len(calls) == 3


def test_connect_error_grouped_under_connect_code():
    """非超时建连失败（拒绝 / DNS）归连接类错误码，同策略处理。"""
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("连接被拒绝")

    gateway, calls = make_gateway(handler)
    with pytest.raises(SemanticError) as excinfo:
        gateway.chat(messages())
    assert excinfo.value.code == E_MODEL_CONNECT_TIMEOUT
    assert len(calls) == 3


def test_http_4xx_has_own_code_and_zero_retries():
    """4xx：配置或鉴权问题，不重试，直接降级。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    gateway, calls = make_gateway(handler)
    with pytest.raises(SemanticError) as excinfo:
        gateway.chat(messages())
    assert excinfo.value.code == E_MODEL_HTTP_4XX
    assert excinfo.value.http_status == 401
    assert len(calls) == 1, "4xx 重试 0 次"
    assert excinfo.value.retry_count == 0


def test_http_4xx_detail_redacts_api_key():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"message": "forbidden"}})

    gateway, calls = make_gateway(handler)
    with pytest.raises(SemanticError) as excinfo:
        gateway.chat(messages())
    assert API_KEY_SENTINEL not in str(excinfo.value)
    assert API_KEY_SENTINEL not in excinfo.value.detail


def test_http_5xx_has_own_code_and_retries_exactly_twice():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "upstream unavailable"}})

    gateway, calls = make_gateway(handler)
    with pytest.raises(SemanticError) as excinfo:
        gateway.chat(messages())
    assert excinfo.value.code == E_MODEL_HTTP_5XX
    assert len(calls) == 3, "5xx 注入时重试恰好 2 次后停（请求计数 = 1 + 2）"
    assert excinfo.value.retry_count == 2


def test_schema_invalid_has_own_code_and_zero_retries():
    """schema 不符：独立错误码（judge 层落码），不重试。"""
    content = "模型输出了一段自由文本，不是 JSON。"
    gateway, calls = make_gateway(lambda request: httpx.Response(200, json=_chat_body(content)))
    outcome = judge_record(CS_R14_CLAUSE, {"record_id": "R1", "record_text": "查房记录"}, gateway=gateway)
    assert outcome.ok is False
    assert outcome.error_code == E_MODEL_SCHEMA_INVALID
    assert len(calls) == 1, "schema 不符重试 0 次"


def test_empty_response_has_own_code_and_zero_retries():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_chat_body("   "))

    gateway, calls = make_gateway(handler)
    with pytest.raises(SemanticError) as excinfo:
        gateway.chat(messages())
    assert excinfo.value.code == E_MODEL_EMPTY_RESPONSE
    assert len(calls) == 1, "空返回不重试"


def _chat_body(content: str) -> dict:
    return {
        "id": "chatcmpl-error-test",
        "model": "error-test-model",
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


# ---------------------------------------------------------------------------
# 退避间隔与重试次数可观测（任务 39 元数据）
# ---------------------------------------------------------------------------


def test_backoff_schedule_exponential_and_observable():
    delays: list[float] = []
    gateway, calls = make_gateway(
        lambda request: httpx.Response(500, json={}),
        backoff_base=0.5,
        sleep=delays.append,
    )
    with pytest.raises(SemanticError) as excinfo:
        gateway.chat(messages())
    assert delays == [0.5, 1.0], "指数退避：0.5s / 1s"
    assert excinfo.value.backoff_schedule == (0.5, 1.0)
    assert excinfo.value.retry_count == 2
    assert len(calls) == 3


def test_retry_count_and_schedule_land_in_audit_metadata():
    """失败路径的重试元数据进调用审计（result_status / retry_count / backoff）。"""
    delays: list[float] = []
    gateway, _ = make_gateway(
        lambda request: httpx.Response(502, json={}),
        backoff_base=0.01,
        sleep=delays.append,
    )
    outcome = judge_record(CS_R14_CLAUSE, {"record_id": "R1", "record_text": "查房记录"}, gateway=gateway)
    assert outcome.ok is False
    assert outcome.error_code == E_MODEL_HTTP_5XX
    assert outcome.audit["result_status"] == "http_5xx"
    assert outcome.audit["retry_count"] == 2
    assert outcome.audit["backoff_schedule_seconds"] == [0.01, 0.02]


def test_success_after_one_retry_records_retry_count():
    states = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        states["n"] += 1
        if states["n"] == 1:
            return httpx.Response(500, json={})
        return httpx.Response(200, json=_chat_body(json.dumps(
            {"verdict": "达标", "evidence_span": "以查房的形式实施患者评估",
             "confidence": 0.9, "reason_code": "OK"}, ensure_ascii=False)))

    delays: list[float] = []
    gateway, calls = make_gateway(handler, backoff_base=0.25, sleep=delays.append)
    response = gateway.chat(messages())
    assert len(calls) == 2
    assert response.retry_count == 1
    assert response.backoff_schedule == (0.25,)
    assert delays == [0.25]


# ---------------------------------------------------------------------------
# 超时双档分开配置
# ---------------------------------------------------------------------------


def test_two_tier_timeout_configuration(monkeypatch):
    monkeypatch.setenv("MODEL_BASE_URL", "https://x.invalid/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-x")
    monkeypatch.setenv("MODEL_NAME", "m")
    monkeypatch.setenv("MODEL_TIMEOUT_SECONDS", "11")
    monkeypatch.setenv("MODEL_CONNECT_TIMEOUT_SECONDS", "3")
    gateway = ModelGateway()
    client = gateway._make_client()
    try:
        assert isinstance(client.timeout, httpx.Timeout)
        assert client.timeout.read == 11.0
        assert client.timeout.connect == 3.0
    finally:
        client.close()


def test_retryable_codes_are_exactly_5xx_and_timeouts():
    """重试白名单口径：仅 5xx 与超时；4xx / schema / 空返回 / 未配置都不重试。"""
    assert RETRYABLE_CODES == frozenset(
        {E_MODEL_CONNECT_TIMEOUT, E_MODEL_READ_TIMEOUT, E_MODEL_HTTP_5XX}
    )
    for code in (E_MODEL_HTTP_4XX, E_MODEL_SCHEMA_INVALID, E_MODEL_EMPTY_RESPONSE):
        assert SemanticError(code).retryable is False