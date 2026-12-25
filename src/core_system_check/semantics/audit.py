"""可审计调用元数据（任务 39）。

每条模型调用都要能事后解释：用了哪个模型、哪个端点、什么提示词、耗时多少、
重试几次、结果状态是什么。**默认不把记录正文写入日志**：记录正文含可识别
信息，元数据只留哈希与摘要 ——

* ``prompt_hash`` / ``input_digest`` / ``schema_hash`` 一律 sha256；
* ``base_url_host`` 只留主机名（不含端口、路径与查询）；
* 任何字段都不得出现 record_text 原文片段（测试断言序列化结果）。
"""

from __future__ import annotations

import hashlib
from typing import Any, Optional
from urllib.parse import urlparse

from core_system_check.semantics.schema import OUTPUT_SCHEMA, canonical_json

#: 元数据字段清单（缺一个即不合格）。
AUDIT_FIELDS: tuple[str, ...] = (
    "model",
    "base_url_host",
    "prompt_hash",
    "schema_hash",
    "latency_ms",
    "retry_count",
    "result_status",
    "input_digest",
)

#: 结果状态取值。
STATUS_OK = "ok"
STATUS_NOT_CONFIGURED = "not_configured"
STATUS_CONNECT_TIMEOUT = "connect_timeout"
STATUS_READ_TIMEOUT = "read_timeout"
STATUS_HTTP_4XX = "http_4xx"
STATUS_HTTP_5XX = "http_5xx"
STATUS_SCHEMA_INVALID = "schema_invalid"
STATUS_EMPTY_RESPONSE = "empty_response"

#: 错误码 → 结果状态（审计元数据用）。
ERROR_CODE_TO_STATUS: dict[str, str] = {
    "E_MODEL_NOT_CONFIGURED": STATUS_NOT_CONFIGURED,
    "E_MODEL_CONNECT_TIMEOUT": STATUS_CONNECT_TIMEOUT,
    "E_MODEL_READ_TIMEOUT": STATUS_READ_TIMEOUT,
    "E_MODEL_HTTP_4XX": STATUS_HTTP_4XX,
    "E_MODEL_HTTP_5XX": STATUS_HTTP_5XX,
    "E_MODEL_SCHEMA_INVALID": STATUS_SCHEMA_INVALID,
    "E_MODEL_EMPTY_RESPONSE": STATUS_EMPTY_RESPONSE,
}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def base_url_host(base_url: str) -> str:
    """只留主机名：去掉端口、路径与查询（审计不暴露端点内部结构）。"""
    if not base_url:
        return ""
    parsed = urlparse(base_url if "://" in base_url else f"//{base_url}")
    return (parsed.hostname or "").lower()


def prompt_hash(messages: Any) -> str:
    """提示词哈希：对规范化后的 messages 取 sha256（不留原文）。"""
    return sha256_text(canonical_json(messages))


def schema_hash() -> str:
    """输出 schema 哈希：schema 换了，哈希必变 —— 对拍与审计可核对版本。"""
    return sha256_text(canonical_json(OUTPUT_SCHEMA))


def input_digest(input_payload: dict) -> str:
    """输入内容摘要：对结构化输入取 sha256（**不留原文**）。"""
    return sha256_text(canonical_json(input_payload))


def build_audit_metadata(
    *,
    model: str,
    base_url: str,
    messages: Any,
    input_payload: dict,
    latency_ms: float,
    retry_count: int,
    result_status: str,
    backoff_schedule: tuple[float, ...] = (),
    extra: Optional[dict] = None,
) -> dict:
    """组装一条调用的全部审计字段。

    ``backoff_schedule`` 是重试间隔（秒）的实测记录，供「退避间隔可查」
    （任务 37 步骤 4）；不在 :data:`AUDIT_FIELDS` 最小清单内，但随元数据落盘。
    """
    metadata: dict[str, Any] = {
        "model": model,
        "base_url_host": base_url_host(base_url),
        "prompt_hash": prompt_hash(messages),
        "schema_hash": schema_hash(),
        "latency_ms": round(float(latency_ms), 3),
        "retry_count": int(retry_count),
        "result_status": result_status,
        "input_digest": input_digest(input_payload),
        "backoff_schedule_seconds": [round(float(item), 6) for item in backoff_schedule],
    }
    if extra:
        metadata.update(extra)
    return metadata


def assert_no_record_text(metadata: dict, forbidden_fragments: tuple[str, ...]) -> list[str]:
    """自检：元数据序列化后不得含记录正文片段。返回违规片段清单（空 = 干净）。"""
    serialized = canonical_json(metadata)
    return [fragment for fragment in forbidden_fragments if fragment and fragment in serialized]