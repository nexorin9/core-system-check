"""语义通道的结构化输入 / 输出 JSON Schema 与校验（任务 36）。

**实现取舍（报告口径）**：不引入 ``jsonschema`` 依赖，schema 以「声明式
字典（供文档与对拍引用）+ 手写校验函数」实现。理由：本项目只有一个输入
形态与一个输出形态，字段固定、无嵌套条件逻辑，手写校验约百行即可覆盖
「缺字段 / 多字段 / 类型不符 / 枚举外取值 / 数值越界」全部要求，且错误
消息是中文、可直接进工单；引依赖反而增加部署面（院内内网单机部署，
依赖越少越稳）。若后续 schema 复杂化（条件必填 / 数组元素校验），再换
``jsonschema`` 不迟 —— 校验函数签名保持不变即可平滑替换。

verdict 枚举与 ``engine/verdicts.py`` 对齐（达标 / 不达标 / 待人工）。
金标准里的「本期豁免」是**批次层**概念（条款在该情形不适用），不是模型
输出取值：模型不得产出「本期豁免」，出现即 schema 不符。

校验失败**不猜、不补全、不接受自由文本**：返回结构体原样保留失败原因。
"""

from __future__ import annotations

import json
from typing import Any

from core_system_check.engine.verdicts import (
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
)

#: 模型输出 verdict 的允许枚举（与判定内核 verdicts.py 对齐）。
MODEL_VERDICTS: tuple[str, ...] = (VERDICT_PASS, VERDICT_FAIL, VERDICT_PENDING)

# ---------------------------------------------------------------------------
# 声明式 schema（JSON Schema 形态，供文档 / 对拍 / 将来替换 jsonschema 用）
# ---------------------------------------------------------------------------

INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["clause_code", "clause_text", "record_text", "record_meta", "roster_hint"],
    "additionalProperties": False,
    "properties": {
        "clause_code": {"type": "string", "minLength": 1},
        "clause_text": {"type": "string", "minLength": 1},
        "record_text": {"type": "string", "minLength": 1},
        "record_meta": {"type": "object"},
        "roster_hint": {"type": ["string", "null"]},
    },
}

OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["verdict", "evidence_span", "confidence", "reason_code"],
    "additionalProperties": False,
    "properties": {
        "verdict": {"type": "string", "enum": list(MODEL_VERDICTS)},
        "evidence_span": {"type": "string"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reason_code": {"type": "string", "minLength": 1},
    },
}


def canonical_json(payload: Any) -> str:
    """规范化 JSON 文本（键排序 + 紧凑分隔），供哈希与摘要使用。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# 手写校验器：返回错误消息列表（空列表 = 通过）
# ---------------------------------------------------------------------------


def _check_type(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "number":
        # bool 是 int 的子类：置信度是 0–1 的数，布尔值一律视为类型不符
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return False


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "array"
    return type(value).__name__


def validate_semantic_input(payload: Any) -> list[str]:
    """校验结构化输入 ``{clause_code, clause_text, record_text, record_meta, roster_hint}``。"""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return [f"输入必须是对象，实际为 {_type_name(payload)}"]
    required = INPUT_SCHEMA["required"]
    for field in required:
        if field not in payload:
            errors.append(f"缺字段：{field}")
    extra = sorted(set(payload) - set(required))
    for field in extra:
        errors.append(f"多字段：{field}")
    for field, spec in INPUT_SCHEMA["properties"].items():
        if field not in payload:
            continue
        value = payload[field]
        expected = spec["type"]
        if isinstance(expected, list):
            if not any(_check_type(value, item) for item in expected):
                errors.append(
                    f"类型不符：{field} 应为 {' 或 '.join(expected)}，实际为 {_type_name(value)}"
                )
            continue
        if not _check_type(value, expected):
            errors.append(f"类型不符：{field} 应为 {expected}，实际为 {_type_name(value)}")
            continue
        if expected == "string" and spec.get("minLength") and not value.strip():
            errors.append(f"空字段：{field} 不得为空")
    return errors


def validate_semantic_output(payload: Any) -> list[str]:
    """校验模型结构化输出 ``{verdict, evidence_span, confidence, reason_code}``。

    覆盖：缺字段 / 多字段 / 类型不符 / 枚举外取值 / confidence 越界。
    确定结论（达标 / 不达标）必须给出非空 evidence_span —— 「判得对」要能被
    回指到记录原文，空证据的确定结论不收。
    """
    errors: list[str] = []
    if not isinstance(payload, dict):
        return [f"输出必须是 JSON 对象，实际为 {_type_name(payload)}"]
    required = OUTPUT_SCHEMA["required"]
    for field in required:
        if field not in payload:
            errors.append(f"缺字段：{field}")
    extra = sorted(set(payload) - set(required))
    for field in extra:
        errors.append(f"多字段：{field}")

    for field, spec in OUTPUT_SCHEMA["properties"].items():
        if field not in payload:
            continue
        value = payload[field]
        if not _check_type(value, spec["type"]):
            errors.append(f"类型不符：{field} 应为 {spec['type']}，实际为 {_type_name(value)}")
            continue
        if "enum" in spec and value not in spec["enum"]:
            errors.append(f"枚举外取值：{field}「{value}」不在 {list(spec['enum'])} 之内")
        if field == "confidence":
            if not (spec["minimum"] <= value <= spec["maximum"]):
                errors.append(f"数值越界：confidence {value} 不在 [{spec['minimum']}, {spec['maximum']}]")
        if field == "reason_code" and spec.get("minLength") and not value.strip():
            errors.append("空字段：reason_code 不得为空")

    verdict = payload.get("verdict")
    evidence = payload.get("evidence_span")
    if (
        verdict in (VERDICT_PASS, VERDICT_FAIL)
        and isinstance(evidence, str)
        and not evidence.strip()
    ):
        errors.append("确定结论（达标 / 不达标）必须给出非空 evidence_span（记录原文依据句）")
    return errors


def parse_model_content(content: str) -> tuple[dict | None, str]:
    """把模型 content 解析为 JSON 对象。

    返回 ``(payload, error)``：解析成功 error 为空；失败时 error 为原样保留
    的失败原因（**不接受自由文本**，不做任何补全或类型猜测）。
    """
    text = (content or "").strip()
    if not text:
        return None, "模型返回空内容"
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"响应内容不是合法 JSON（不接受自由文本）：{exc}"
    if not isinstance(payload, dict):
        return None, f"响应内容必须是 JSON 对象，实际为 {_type_name(payload)}"
    return payload, ""