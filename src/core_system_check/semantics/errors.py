"""语义通道（M-E）错误码与异常类型。

六类可区分错误码（spec §9 错误语义）：连接超时 / 读超时 / HTTP 4xx / 5xx /
schema 不符 / 空返回；另加配置面的「模型未配置」（任务 10 步骤 2）。

错误码经 :func:`core_system_check.errors.register_error_codes` 在本模块导入时
登记，**不占基础表**（与 ``E_ENTITY_CONFLICT`` 等扩展码同一做法：多模块并行
开发时各管各的码，避免改同一张表冲突）。

重试口径（任务 37，与 spec §9「仅 5xx 与超时可重试」对齐）：

* 可重试（≤2 次指数退避）：``E_MODEL_HTTP_5XX``、``E_MODEL_READ_TIMEOUT``、
  ``E_MODEL_CONNECT_TIMEOUT`` —— spec 原文的「超时」含连接超时与读超时两档，
  故两档都可重试；非超时的建连失败（拒绝 / DNS）归入连接类同策略处理，
  取舍详见 ``gateway.py`` 模块注释。
* 不重试、直接降级：``E_MODEL_HTTP_4XX``（配置或鉴权问题，重试没有意义）、
  ``E_MODEL_SCHEMA_INVALID``（模型输出不合规，重试同一段提示词没有意义）、
  ``E_MODEL_EMPTY_RESPONSE``、``E_MODEL_NOT_CONFIGURED``。
"""

from __future__ import annotations

from core_system_check.errors import ErrorCode, action, meaning, register_error_codes


def _c(code: str, meaning_text: str, action_text: str) -> ErrorCode:
    return ErrorCode(code=code, meaning=meaning_text, action=action_text)


#: 错误码字面量（业务代码只引用常量，不散写字符串）。
E_MODEL_NOT_CONFIGURED = "E_MODEL_NOT_CONFIGURED"
E_MODEL_CONNECT_TIMEOUT = "E_MODEL_CONNECT_TIMEOUT"
E_MODEL_READ_TIMEOUT = "E_MODEL_READ_TIMEOUT"
E_MODEL_HTTP_4XX = "E_MODEL_HTTP_4XX"
E_MODEL_HTTP_5XX = "E_MODEL_HTTP_5XX"
E_MODEL_SCHEMA_INVALID = "E_MODEL_SCHEMA_INVALID"
E_MODEL_EMPTY_RESPONSE = "E_MODEL_EMPTY_RESPONSE"

SEMANTIC_ERROR_CODES: tuple[ErrorCode, ...] = (
    _c(
        E_MODEL_NOT_CONFIGURED,
        "模型未配置：MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME 缺失",
        "在部署环境补齐 MODEL_* 环境变量后重跑；未配置时语义条款整体降级为待人工，不发任何请求",
    ),
    _c(
        E_MODEL_CONNECT_TIMEOUT,
        "连接模型端点超时或建连失败（建连未完成 / 连接被拒 / 域名解析失败）",
        "核对 MODEL_BASE_URL 与内网可达性、确认端点监听状态；持续不可达时本批按降级路径处理",
    ),
    _c(
        E_MODEL_READ_TIMEOUT,
        "读取模型响应超时（已建连未读完）",
        "对端响应慢，可调大 MODEL_TIMEOUT_SECONDS 后重试；持续超时按降级路径处理",
    ),
    _c(
        E_MODEL_HTTP_4XX,
        "HTTP 4xx：模型端点报告配置或鉴权问题（不重试）",
        "核对 MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME 与端点侧的授权，更正后重跑",
    ),
    _c(
        E_MODEL_HTTP_5XX,
        "HTTP 5xx：模型服务端内部错误（已按指数退避重试仍失败）",
        "稍后重跑；持续出现请联系端点维护方并附批次时间与审计元数据",
    ),
    _c(
        E_MODEL_SCHEMA_INVALID,
        "模型输出不符合结构化 schema（不猜、不补全、不接受自由文本）",
        "该条转待人工；若批量出现，修订提示词或更换模型后端点，不要放宽校验",
    ),
    _c(
        E_MODEL_EMPTY_RESPONSE,
        "模型返回空内容（content 为空 / 响应体缺失 choices）",
        "该条转待人工；检查端点是否正常运行、是否被网关截断",
    ),
)

register_error_codes(SEMANTIC_ERROR_CODES)

#: 可重试错误码（仅 5xx 与超时；其余直接降级）。
RETRYABLE_CODES: frozenset[str] = frozenset(
    {E_MODEL_CONNECT_TIMEOUT, E_MODEL_READ_TIMEOUT, E_MODEL_HTTP_5XX}
)

#: 全部语义通道错误码（测试与文档引用）。
ALL_SEMANTIC_CODES: tuple[str, ...] = tuple(item.code for item in SEMANTIC_ERROR_CODES)


class SemanticError(Exception):
    """语义通道终态失败。

    携带：错误码、已脱敏的 detail、以及**可审计的重试元数据**
    （``retry_count`` / ``backoff_schedule`` / ``latency_ms`` / ``http_status``），
    供 judge 层落入调用元数据（任务 39）——失败也要能事后解释。
    """

    def __init__(
        self,
        code: str,
        detail: str = "",
        *,
        retry_count: int = 0,
        backoff_schedule: tuple[float, ...] = (),
        latency_ms: float = 0.0,
        http_status: int | None = None,
    ) -> None:
        if code not in ALL_SEMANTIC_CODES:
            raise KeyError(f"未登记的语义通道错误码: {code}")
        self.code = code
        self.detail = detail
        self.retry_count = retry_count
        self.backoff_schedule = tuple(backoff_schedule)
        self.latency_ms = latency_ms
        self.http_status = http_status
        super().__init__(f"{code} {meaning(code)}{('：' + detail) if detail else ''}")

    @property
    def action(self) -> str:
        """中文处置提示（直接贴工单）。"""
        return action(self.code)

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE_CODES