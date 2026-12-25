"""任务 10：单一 ModelGateway + 配置面 + 业务层零厂商 SDK。

断言重点：

* 未配置 MODEL_BASE_URL / MODEL_API_KEY（/ MODEL_NAME）时报
  ``E_MODEL_NOT_CONFIGURED``，**httpx 请求计数为 0**；
* 配置全部经环境变量（config.py）读取，双档超时分开；
* 网关只做「发请求 → 解析响应 → 返回结构化结果」，不含判定逻辑；
* 协议替身（httpx.MockTransport，仅测试数据层）跑通完整请求响应；
* 架构扫描：业务层模块无 openai / anthropic 等厂商 SDK import，
  gateway.py 用 httpx 属合规。
"""

from __future__ import annotations

import json
import pathlib
import re
from typing import Callable

import httpx
import pytest

from core_system_check.semantics import ModelGateway, SemanticError
from core_system_check.semantics.errors import E_MODEL_NOT_CONFIGURED
from core_system_check.semantics.gateway import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_READ_TIMEOUT_SECONDS,
    MAX_RETRIES_CAP,
    JSON_OBJECT_RESPONSE_FORMAT,
)

SRC_ROOT = pathlib.Path(__file__).resolve().parents[1] / "src" / "core_system_check"

MODEL_ENV_KEYS = (
    "MODEL_BASE_URL",
    "MODEL_API_KEY",
    "MODEL_NAME",
    "MODEL_TIMEOUT_SECONDS",
    "MODEL_CONNECT_TIMEOUT_SECONDS",
    "MODEL_MAX_RETRIES",
)

#: 厂商 SDK import 扫描（任务 10 步骤 4 / 任务 39 步骤 4 共用）。
VENDOR_IMPORT_RE = re.compile(
    r"^\s*(?:import|from)\s+(?:"
    r"openai|anthropic|google\.generativeai|genai|dashscope|zhipuai|"
    r"mistralai|cohere|google\.cloud\.vertexai|boto3|bedrock)"
    r"(?:\.|\s|,|$)",
    re.MULTILINE,
)


def find_vendor_sdk_imports(root: pathlib.Path) -> list[tuple[pathlib.Path, int, str]]:
    """扫描 ``root`` 下全部 .py，返回厂商 SDK import 命中（文件, 行号, 原文）。"""
    hits: list[tuple[pathlib.Path, int, str]] = []
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for match in VENDOR_IMPORT_RE.finditer(text):
            line_no = text.count("\n", 0, match.start()) + 1
            hits.append((path, line_no, match.group(0).strip()))
    return hits


@pytest.fixture(autouse=True)
def clean_model_env(monkeypatch):
    """每个用例都从「未配置」出发，避免宿主环境变量干扰断言。"""
    for key in MODEL_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def make_counting_transport(handler: Callable[[httpx.Request], httpx.Response]):
    """计数型协议替身：记录每一次 HTTP 请求（仅测试数据层）。"""
    calls: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    return httpx.MockTransport(wrapped), calls


def openai_style_response(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-gateway-test",
            "model": "test-model",
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        },
    )


# ---------------------------------------------------------------------------
# 配置面：未配置明确报错，不发请求
# ---------------------------------------------------------------------------


def test_unconfigured_raises_model_not_configured_with_zero_requests():
    transport, calls = make_counting_transport(lambda req: openai_style_response("{}"))
    gateway = ModelGateway(transport=transport)
    with pytest.raises(SemanticError) as excinfo:
        gateway.chat([{"role": "user", "content": "判定这条记录"}])
    assert excinfo.value.code == E_MODEL_NOT_CONFIGURED
    assert "MODEL_BASE_URL" in excinfo.value.detail
    assert calls == [], "未配置时 httpx 请求计数必须为 0"


def test_missing_api_key_only_also_unconfigured():
    transport, calls = make_counting_transport(lambda req: openai_style_response("{}"))
    gateway = ModelGateway(
        base_url="https://model.internal.example/v1",
        model="test-model",
        transport=transport,
    )
    assert gateway.configured is False
    assert gateway.missing_config_keys == ("MODEL_API_KEY",)
    with pytest.raises(SemanticError) as excinfo:
        gateway.chat([{"role": "user", "content": "x"}])
    assert excinfo.value.code == E_MODEL_NOT_CONFIGURED
    assert calls == []


def test_config_read_from_env(monkeypatch):
    monkeypatch.setenv("MODEL_BASE_URL", "https://model.internal.example-hospital.cn/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-env-test-key")
    monkeypatch.setenv("MODEL_NAME", "env-model")
    transport, calls = make_counting_transport(
        lambda req: openai_style_response(json.dumps({"verdict": "待人工"}, ensure_ascii=False))
    )
    gateway = ModelGateway(transport=transport)
    assert gateway.configured is True
    assert gateway.base_url == "https://model.internal.example-hospital.cn/v1"
    assert gateway.model == "env-model"
    response = gateway.chat(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
        response_format=JSON_OBJECT_RESPONSE_FORMAT,
    )
    assert response.content.startswith("{")
    assert len(calls) == 1


def test_timeout_two_tiers_from_env(monkeypatch):
    """超时双档分开配置：连接超时与读超时来自不同环境变量。"""
    monkeypatch.setenv("MODEL_BASE_URL", "https://x.invalid/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-x")
    monkeypatch.setenv("MODEL_NAME", "m")
    monkeypatch.setenv("MODEL_TIMEOUT_SECONDS", "7.5")
    monkeypatch.setenv("MODEL_CONNECT_TIMEOUT_SECONDS", "2")
    gateway = ModelGateway()
    assert gateway.read_timeout == 7.5
    assert gateway.connect_timeout == 2.0
    client = gateway._make_client()
    try:
        assert client.timeout.connect == 2.0
        assert client.timeout.read == 7.5
    finally:
        client.close()


def test_timeout_defaults_when_env_missing():
    gateway = ModelGateway()
    assert gateway.read_timeout == DEFAULT_READ_TIMEOUT_SECONDS
    assert gateway.connect_timeout == DEFAULT_CONNECT_TIMEOUT_SECONDS


def test_max_retries_from_env_clamped_to_spec_cap(monkeypatch):
    monkeypatch.setenv("MODEL_BASE_URL", "https://x.invalid/v1")
    monkeypatch.setenv("MODEL_API_KEY", "sk-x")
    monkeypatch.setenv("MODEL_NAME", "m")
    monkeypatch.setenv("MODEL_MAX_RETRIES", "9")
    gateway = ModelGateway()
    assert gateway.max_retries == MAX_RETRIES_CAP, "配置更大也截断到规格上限 2"
    monkeypatch.setenv("MODEL_MAX_RETRIES", "0")
    assert ModelGateway().max_retries == 0


# ---------------------------------------------------------------------------
# 协议边界：完整请求响应（协议替身仅测试数据层）
# ---------------------------------------------------------------------------


def test_full_request_response_roundtrip_via_mock_transport():
    transport, calls = make_counting_transport(
        lambda req: openai_style_response(json.dumps({"verdict": "达标"}, ensure_ascii=False))
    )
    gateway = ModelGateway(
        base_url="https://model.internal.example/v1",
        api_key="sk-roundtrip",
        model="roundtrip-model",
        transport=transport,
    )
    messages = [
        {"role": "system", "content": "你是语义判定协办模块"},
        {"role": "user", "content": "判定这条记录"},
    ]
    response = gateway.chat(messages, response_format=JSON_OBJECT_RESPONSE_FORMAT)
    assert len(calls) == 1
    request = calls[0]
    assert request.method == "POST"
    assert str(request.url) == "https://model.internal.example/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer sk-roundtrip"
    body = json.loads(request.content.decode("utf-8"))
    assert body["model"] == "roundtrip-model"
    assert body["messages"] == messages
    assert body["response_format"] == {"type": "json_object"}
    assert response.http_status == 200
    assert response.response_id == "chatcmpl-gateway-test"
    assert response.finish_reason == "stop"
    assert response.usage["total_tokens"] == 120
    assert response.attempts == 1
    assert response.retry_count == 0


def test_gateway_has_no_judgment_logic():
    """网关源码不得出现判定语义（判定 / 提示词编排在 judge.py）。"""
    text = (SRC_ROOT / "semantics" / "gateway.py").read_text(encoding="utf-8")
    for forbidden in ("达标", "不达标", "待人工", "SYSTEM_PROMPT ="):
        assert forbidden not in text, f"gateway.py 不得含判定逻辑：{forbidden!r}"


def test_request_log_records_digest_not_raw_text():
    """请求日志可核实逐条性，但默认不写入消息原文（记录正文敏感）。"""
    secret_text = "查房：本例以查房的形式实施患者评估，据此调整诊疗方案。"
    transport, _ = make_counting_transport(lambda req: openai_style_response("{}"))
    gateway = ModelGateway(
        base_url="https://x.invalid/v1", api_key="sk-x", model="m", transport=transport
    )
    messages = [{"role": "user", "content": secret_text}]
    gateway.chat(messages)
    assert len(gateway.request_log) == 1
    entry = gateway.request_log[0]
    assert entry.url == "https://x.invalid/v1/chat/completions"
    assert len(entry.messages_digest) == 64
    serialized = json.dumps(
        [entry.__dict__ for entry in gateway.request_log], ensure_ascii=False
    )
    assert secret_text not in serialized
    assert "查房" not in serialized


# ---------------------------------------------------------------------------
# 架构断言：业务层零厂商 SDK
# ---------------------------------------------------------------------------


def test_business_layer_has_no_vendor_sdk_imports():
    hits = find_vendor_sdk_imports(SRC_ROOT)
    assert hits == [], f"业务层出现厂商 SDK import：{hits}"


def test_gateway_uses_httpx_and_is_compliant():
    text = (SRC_ROOT / "semantics" / "gateway.py").read_text(encoding="utf-8")
    assert "import httpx" in text, "gateway.py 必须用 httpx 直连"
    assert not VENDOR_IMPORT_RE.search(text)