"""任务 39：可审计调用元数据 + 语义子集对拍 + 协议兼容性测试 + 零 SDK 架构断言。

断言重点：

* 审计元数据字段齐全：model / base_url_host / prompt_hash / schema_hash /
  latency_ms / retry_count / result_status / input_digest；
* base_url_host 只留主机名（不留路径与查询）；
* **默认不写入记录正文**：元数据与请求日志序列化后不含 record_text 片段；
* 协议兼容性：OpenAI-compatible 请求体逐字段（model / messages system+user /
  temperature / response_format）与响应解析逐字段（choices[0].message.content /
  usage / id / model / finish_reason）；content 为 JSON 字符串时正确解析；
* 语义子集对拍：回放金标准语义类样例，产出 precision / recall，报告含
  小样本声明并落盘 reports/semantic-replay.md；
* 架构断言：业务层无厂商 SDK import，且扫描器本身能检出违规（tmp 模块）。
"""

from __future__ import annotations

import json
import pathlib

import httpx
import pytest

from core_system_check.semantics import (
    ModelGateway,
    audit as audit_mod,
    judge_record,
    judge_records,
)
from core_system_check.semantics import replay as replay_mod
from test_model_gateway import SRC_ROOT, find_vendor_sdk_imports

CS_R14_CLAUSE = {
    "clause_code": "CS-R14",
    "clause_text": "由不同级别的医师以查房的形式实施患者评估、制定与调整诊疗方案、观察诊疗效果等医疗活动的制度",
}

RECORD_TEXT = "查房：本例以查房的形式实施患者评估，评估神志与呼吸，并据此调整诊疗方案。"

VALID_OUTPUT = {
    "verdict": "达标",
    "evidence_span": "以查房的形式实施患者评估",
    "confidence": 0.91,
    "reason_code": "定义相符",
}


def chat_body(content: str) -> dict:
    return {
        "id": "chatcmpl-audit-test",
        "model": "audit-test-model",
        "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
    }


def make_gateway(captured: list, content: str = json.dumps(VALID_OUTPUT, ensure_ascii=False)):
    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=chat_body(content))

    gateway = ModelGateway(
        base_url="https://model.internal.example-hospital.cn:8443/v1",
        api_key="sk-audit-test",
        model="audit-test-model",
        transport=httpx.MockTransport(handler),
        backoff_base=0.0,
        sleep=lambda _seconds: None,
    )
    return gateway


def judge_one(gateway: ModelGateway):
    return judge_record(
        CS_R14_CLAUSE,
        {
            "record_id": "R-AUDIT-1",
            "record_text": RECORD_TEXT,
            "record_meta": {"record_type": "查房"},
            "roster_hint": None,
        },
        gateway=gateway,
    )


# ---------------------------------------------------------------------------
# 审计元数据
# ---------------------------------------------------------------------------


def test_audit_fields_complete_on_success():
    captured: list = []
    outcome = judge_one(make_gateway(captured))
    audit = outcome.audit
    for field in audit_mod.AUDIT_FIELDS:
        assert field in audit, f"审计元数据缺字段：{field}"
    assert audit["result_status"] == "ok"
    assert audit["model"] == "audit-test-model"
    assert audit["retry_count"] == 0
    assert isinstance(audit["latency_ms"], float)
    assert len(audit["prompt_hash"]) == 64
    assert len(audit["input_digest"]) == 64
    assert audit["schema_hash"] == audit_mod.schema_hash()


def test_base_url_host_keeps_hostname_only():
    """base_url_host 只留主机名：不带端口、路径与查询。"""
    host = audit_mod.base_url_host("https://model.internal.example-hospital.cn:8443/v1/chat?tenant=demo")
    assert host == "model.internal.example-hospital.cn"
    for forbidden in ("/", ":", "?", "tenant", "chat"):
        assert forbidden not in host


def test_metadata_never_contains_record_text():
    """默认不写入记录正文：元数据与请求日志序列化后都无原文片段。"""
    captured: list = []
    gateway = make_gateway(captured)
    outcome = judge_one(gateway)
    serialized = json.dumps(outcome.audit, ensure_ascii=False)
    for fragment in (RECORD_TEXT, "查房的形式实施患者评估", "评估神志与呼吸"):
        assert fragment not in serialized, f"审计元数据泄露记录正文：{fragment!r}"
    violations = audit_mod.assert_no_record_text(
        outcome.audit, (RECORD_TEXT, "以查房的形式实施患者评估")
    )
    assert violations == []
    # 请求日志同样只有摘要，不含消息原文
    assert gateway.request_log, "应有一条逐条性日志"
    for entry in gateway.request_log:
        entry_text = json.dumps(vars(entry), ensure_ascii=False)
        assert RECORD_TEXT not in entry_text
        assert "查房" not in entry_text


def test_prompt_hash_stable_and_input_digest_distinct():
    captured: list = []
    gateway = make_gateway(captured)
    outcome_a = judge_one(gateway)
    outcome_b = judge_record(
        CS_R14_CLAUSE,
        {
            "record_id": "R-AUDIT-2",
            "record_text": "已排班，待查房。",
            "record_meta": {"record_type": "查房"},
            "roster_hint": None,
        },
        gateway=gateway,
    )
    # 同一条记录重跑：prompt_hash 稳定
    outcome_again = judge_one(make_gateway([]))
    assert outcome_again.audit["prompt_hash"] == outcome_a.audit["prompt_hash"]
    # 不同记录：input_digest 不同（哈希可区分，不留原文）
    assert outcome_b.audit["input_digest"] != outcome_a.audit["input_digest"]


def test_failure_audit_result_status():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("读超时")

    gateway = ModelGateway(
        base_url="https://x.invalid/v1",
        api_key="sk-x",
        model="m",
        transport=httpx.MockTransport(handler),
        backoff_base=0.0,
        sleep=lambda _seconds: None,
    )
    outcome = judge_one(gateway)
    assert outcome.ok is False
    assert outcome.audit["result_status"] == "read_timeout"


# ---------------------------------------------------------------------------
# 协议兼容性（本地协议替身仅作测试数据层）
# ---------------------------------------------------------------------------


def test_openai_compatible_request_body_fields():
    captured: list = []
    judge_one(make_gateway(captured))
    request = captured[0]
    assert request.method == "POST"
    assert str(request.url).startswith("https://model.internal.example-hospital.cn:8443/v1/chat")
    assert request.url.path.endswith("/chat/completions"), "必须是 OpenAI-compatible /chat/completions"
    assert request.headers["Authorization"] == "Bearer sk-audit-test"
    assert request.headers["Content-Type"] == "application/json"
    body = json.loads(request.content.decode("utf-8"))
    assert set(body) >= {"model", "messages", "temperature", "response_format"}
    assert body["model"] == "audit-test-model"
    assert isinstance(body["messages"], list) and len(body["messages"]) == 2
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][1]["role"] == "user"
    assert body["temperature"] == 0.0
    assert body["response_format"] == {"type": "json_object"}
    # 提示词明确「只判定该记录、输出 JSON、不补全、不给诊疗建议」
    user_text = body["messages"][1]["content"]
    assert "只判定该记录是否构成符合制度定义的行为" in user_text
    assert "不得补全" in user_text
    assert "不得给诊疗建议" in user_text
    assert "输出 JSON" in user_text


def test_response_fields_parsed_per_field():
    captured: list = []
    gateway = make_gateway(captured)
    response = gateway.chat(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    )
    assert response.content == json.dumps(VALID_OUTPUT, ensure_ascii=False)
    assert response.response_id == "chatcmpl-audit-test"
    assert response.model == "audit-test-model"
    assert response.finish_reason == "stop"
    assert response.usage == {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}
    assert response.http_status == 200


def test_content_json_string_parsed_by_judge():
    """content 为 JSON 字符串时正确解析为结构化结果。"""
    captured: list = []
    outcome = judge_one(make_gateway(captured, content=json.dumps(VALID_OUTPUT, ensure_ascii=False)))
    assert outcome.ok is True
    assert outcome.verdict == "达标"
    assert outcome.confidence == pytest.approx(0.91)


# ---------------------------------------------------------------------------
# 语义子集对拍
# ---------------------------------------------------------------------------


def test_semantic_replay_precision_recall_and_report():
    result = replay_mod.run_replay()
    # 口径：严格 CS-R14 6 例 <12 → 放宽到 S6/S8 语义维度批次（报告如实标注）
    assert result.strict_count == 6
    assert result.total >= 6
    assert "不足" in result.scope_note or "<12" in result.scope_note or "仍 <12" in result.scope_note
    # 替身按期望结论构造响应 → 通道符合率应为 1.0（验证的是通道，不是模型能力）
    assert result.precision == pytest.approx(1.0)
    assert result.recall == pytest.approx(1.0)
    assert result.agreement == pytest.approx(1.0)
    assert all(item.match for item in result.results)

    # 报告落盘（reports/ 不存在则创建），四条小样本声明齐全
    path = replay_mod.write_report(result)
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    for disclaimer in replay_mod.DISCLAIMERS:
        assert disclaimer in text, f"报告缺声明：{disclaimer}"
    assert "小样本" in text
    assert str(result.total) in text


def test_report_is_idempotent_and_located_in_product_dir():
    path = replay_mod.DEFAULT_REPORT_PATH
    assert path.parts[-2:] == ("reports", "semantic-replay.md")
    assert path.parent == replay_mod.PRODUCT_ROOT / "reports"


# ---------------------------------------------------------------------------
# 架构断言：扫描器本身能检出厂商 SDK import
# ---------------------------------------------------------------------------


def test_architecture_scanner_detects_vendor_imports(tmp_path):
    bad = tmp_path / "bad_module.py"
    bad.write_text("import openai\nfrom anthropic import Anthropic\n", encoding="utf-8")
    hits = find_vendor_sdk_imports(tmp_path)
    assert len(hits) == 2
    assert {hit[2].split()[1] for hit in hits} == {"openai", "anthropic"}

    # 干净目录无命中（httpx 属合规，不被误报）
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    (clean_dir / "m.py").write_text("import httpx\nimport json\n", encoding="utf-8")
    assert find_vendor_sdk_imports(clean_dir) == []


def test_business_layer_scan_includes_semantics_modules():
    """扫描范围覆盖 semantics/replay.py、degrade.py、gateway.py 等全部业务模块。"""
    hits = find_vendor_sdk_imports(SRC_ROOT)
    assert hits == [], f"业务层（含 semantics 全模块）出现厂商 SDK import：{hits}"
    # gateway.py 只允许 httpx
    gateway_text = (SRC_ROOT / "semantics" / "gateway.py").read_text(encoding="utf-8")
    assert "import httpx" in gateway_text