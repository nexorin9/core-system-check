"""M-E 语义通道（模型只占 CS-R14 一席）。

模块分工：

* :mod:`errors` —— 六类可区分错误码 + 「模型未配置」，经 ``register_error_codes``
  登记（不占基础表）；
* :mod:`schema` —— 结构化输入 / 输出 JSON Schema 与手写校验器（不引 jsonschema
  依赖，取舍见模块注释）；
* :mod:`gateway` —— 单一 ModelGateway：httpx 直连 OpenAI-compatible
  ``/chat/completions``，不含判定逻辑；业务层零厂商 SDK；
* :mod:`audit` —— 可审计调用元数据（默认不写入记录正文）；
* :mod:`judge` —— 判定侧：提示词编排 + 逐条调用（engine 注入点
  ``judge_record(clause, record, *, gateway) -> SemanticOutcome``）；
* :mod:`degrade` —— 降级路径契约：全待人工 + 降级批标记 + 不推进不写回 +
  恢复后补齐；
* :mod:`replay` —— 语义子集对拍回放器（协议替身仅测试数据层）。
"""

from core_system_check.semantics.degrade import (
    DEGRADED_SUMMARY_TEXT,
    SEMANTIC_CLAUSE_CODE,
    DegradedBatchPatch,
    apply_degraded_patch,
    build_degraded_batch_patch,
    degraded_export_annotation,
    degraded_rows_from_outcomes,
    degraded_tray_badge,
    pending_manual_row,
    replace_degraded_verdicts,
)
from core_system_check.semantics.errors import (
    ALL_SEMANTIC_CODES,
    E_MODEL_CONNECT_TIMEOUT,
    E_MODEL_EMPTY_RESPONSE,
    E_MODEL_HTTP_4XX,
    E_MODEL_HTTP_5XX,
    E_MODEL_NOT_CONFIGURED,
    E_MODEL_READ_TIMEOUT,
    E_MODEL_SCHEMA_INVALID,
    SEMANTIC_ERROR_CODES,
    SemanticError,
)
from core_system_check.semantics.gateway import (
    JSON_OBJECT_RESPONSE_FORMAT,
    GatewayResponse,
    ModelGateway,
)
from core_system_check.semantics.judge import (
    SemanticOutcome,
    build_messages,
    build_semantic_input,
    judge_record,
    judge_records,
)
from core_system_check.semantics.schema import (
    INPUT_SCHEMA,
    MODEL_VERDICTS,
    OUTPUT_SCHEMA,
    parse_model_content,
    validate_semantic_input,
    validate_semantic_output,
)

__all__ = [
    "ALL_SEMANTIC_CODES",
    "DEGRADED_SUMMARY_TEXT",
    "DegradedBatchPatch",
    "E_MODEL_CONNECT_TIMEOUT",
    "E_MODEL_EMPTY_RESPONSE",
    "E_MODEL_HTTP_4XX",
    "E_MODEL_HTTP_5XX",
    "E_MODEL_NOT_CONFIGURED",
    "E_MODEL_READ_TIMEOUT",
    "E_MODEL_SCHEMA_INVALID",
    "GatewayResponse",
    "INPUT_SCHEMA",
    "JSON_OBJECT_RESPONSE_FORMAT",
    "MODEL_VERDICTS",
    "ModelGateway",
    "OUTPUT_SCHEMA",
    "SEMANTIC_CLAUSE_CODE",
    "SEMANTIC_ERROR_CODES",
    "SemanticError",
    "SemanticOutcome",
    "apply_degraded_patch",
    "build_degraded_batch_patch",
    "build_messages",
    "build_semantic_input",
    "degraded_export_annotation",
    "degraded_rows_from_outcomes",
    "degraded_tray_badge",
    "judge_record",
    "judge_records",
    "parse_model_content",
    "pending_manual_row",
    "replace_degraded_verdicts",
    "validate_semantic_input",
    "validate_semantic_output",
]