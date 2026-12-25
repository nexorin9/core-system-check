"""单一 ModelGateway：httpx 直连 OpenAI-compatible ``/chat/completions``（任务 10）。

纪律（spec §9 + 任务 10）：

* **业务层零厂商 SDK** —— 本模块只用 ``httpx``，不 import openai / anthropic
  或任何厂商 SDK；模型可替换性靠这一个网关保证，不靠自觉。
* **协议边界** —— 网关只做「发请求 → 解析响应 → 返回结构化结果」，
  **不含任何判定逻辑**；判定 / 提示词编排在 :mod:`semantics.judge`。
* **配置面** —— base_url / api_key / model / 双档超时 / 重试上限全部经
  :mod:`core_system_check.config` 从环境变量读（MODEL_BASE_URL /
  MODEL_API_KEY / MODEL_NAME / MODEL_TIMEOUT_SECONDS /
  MODEL_CONNECT_TIMEOUT_SECONDS / MODEL_MAX_RETRIES）。
* **未配置不发请求** —— MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME 任一
  缺失即报 ``E_MODEL_NOT_CONFIGURED``，httpx 请求计数为 0。
* **协议替身只在测试数据层** —— ``transport`` 参数注入 httpx.MockTransport；
  生产走真实网络，产品代码保留真实协议边界。

重试策略（任务 37 步骤 2，取舍如实记录）：

* **仅 5xx 与超时可重试，≤2 次指数退避**（间隔 = ``backoff_base * 2**(n-1)``，
  缺省 0.5s / 1s；测试把基数注入为毫秒级以免拖慢）。
* **4xx 与 schema 不符不重试，直接降级**（schema 不符在 judge 层判定，
  网关天然不重试）。
* **连接超时的取舍**：spec §9 原文是「仅 5xx 与**超时**可重试」，「超时」
  含连接超时与读超时两档，故本实现把连接超时与读超时**都**按 ≤2 次指数
  退避处理（与任务文本「超时含连接/读则都可重试」一致）。非超时的建连
  失败（连接被拒 / DNS 失败，``httpx.ConnectError``）归入连接类错误码
  ``E_MODEL_CONNECT_TIMEOUT``、按同一策略重试 —— 端点没起来时同批内重试
  成功率低，但退避间隔可控，且与「模型不可达 → 降级」路径自然衔接。
* ``MODEL_MAX_RETRIES`` 可配置，但**截断到 ≤2**（规格硬上限）。

逐条性可核实：每次 :meth:`chat` 调用在 :attr:`request_log` 落一条记录
（url + 提示词哈希摘要），**不落消息原文**（记录正文属敏感内容，默认
不写入日志）；N 条记录 → N 次 HTTP 请求由测试断言。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import urlsplit, urlunsplit

import httpx

from core_system_check import config
from core_system_check.semantics.audit import prompt_hash
from core_system_check.semantics.errors import (
    E_MODEL_CONNECT_TIMEOUT,
    E_MODEL_HTTP_4XX,
    E_MODEL_HTTP_5XX,
    E_MODEL_NOT_CONFIGURED,
    E_MODEL_EMPTY_RESPONSE,
    E_MODEL_READ_TIMEOUT,
    SemanticError,
)

#: 双档超时缺省值（与 .env.example 的示例值一致）。
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_READ_TIMEOUT_SECONDS = 30.0

#: 重试上限：规格硬上限 2 次（任务 37）。
MAX_RETRIES_CAP = 2
DEFAULT_MAX_RETRIES = 2

#: 指数退避基数（秒）。测试注入毫秒级基数以免拖慢。
DEFAULT_BACKOFF_BASE_SECONDS = 0.5

#: 判定通道 temperature 缺省：语义判定要可复现，取 0。
DEFAULT_TEMPERATURE = 0.0

#: OpenAI-compatible 结构化输出开关（请求体字段名与官方 API 一致）。
JSON_OBJECT_RESPONSE_FORMAT: dict[str, str] = {"type": "json_object"}


@dataclass(frozen=True)
class GatewayResponse:
    """一次成功调用的结构化结果（网关只解析，不判定）。"""

    content: str
    usage: dict
    response_id: str
    model: str
    finish_reason: str
    http_status: int
    latency_ms: float
    retry_count: int
    backoff_schedule: tuple[float, ...]
    attempts: int


@dataclass
class RequestLogEntry:
    """逐条性审计：一次 chat 调用一条（不含消息原文）。"""

    url: str
    messages_digest: str
    model: str
    attempt: int = 1


@dataclass
class ModelGateway:
    """单一模型网关。所有参数缺省时从环境变量读（经 config.py，缺失不抛）。"""

    base_url: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None
    connect_timeout: Optional[float] = None
    read_timeout: Optional[float] = None
    max_retries: Optional[int] = None
    backoff_base: float = DEFAULT_BACKOFF_BASE_SECONDS
    transport: Optional[httpx.BaseTransport] = None
    sleep: Callable[[float], None] = time.sleep
    request_log: list[RequestLogEntry] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.base_url = self._normalize_base_url(
            self.base_url or config.model_base_url() or ""
        )
        self.api_key = self.api_key or config.model_api_key()
        self.model = self.model or config.model_name()
        self.connect_timeout = (
            self.connect_timeout
            if self.connect_timeout is not None
            else (config.model_connect_timeout_seconds() or DEFAULT_CONNECT_TIMEOUT_SECONDS)
        )
        self.read_timeout = (
            self.read_timeout
            if self.read_timeout is not None
            else (config.model_timeout_seconds() or DEFAULT_READ_TIMEOUT_SECONDS)
        )
        if self.max_retries is None:
            self.max_retries = config.model_max_retries()
        if self.max_retries is None:
            self.max_retries = DEFAULT_MAX_RETRIES
        # 规格硬上限：仅 5xx 与超时可重试 ≤2 次，配置更大也截断。
        self.max_retries = max(0, min(int(self.max_retries), MAX_RETRIES_CAP))

    # --- 配置面 ------------------------------------------------------------

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    @property
    def missing_config_keys(self) -> tuple[str, ...]:
        missing = []
        if not self.base_url:
            missing.append("MODEL_BASE_URL")
        if not self.api_key:
            missing.append("MODEL_API_KEY")
        if not self.model:
            missing.append("MODEL_NAME")
        return tuple(missing)

    # --- 请求 ---------------------------------------------------------------

    def chat(
        self,
        messages: list[dict],
        *,
        temperature: float = DEFAULT_TEMPERATURE,
        response_format: Optional[dict] = None,
    ) -> GatewayResponse:
        """发一次 OpenAI-compatible ``/chat/completions`` 请求并解析响应。

        失败抛 :class:`SemanticError`（含重试元数据）；**不含任何判定逻辑**。
        """
        if not self.configured:
            # 未配置：明确报错，不发任何请求（httpx 请求计数为 0）。
            raise SemanticError(
                E_MODEL_NOT_CONFIGURED,
                "缺失配置项：" + "、".join(self.missing_config_keys),
            )

        url = f"{self.base_url}/chat/completions"
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if response_format is not None:
            body["response_format"] = response_format
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        # 逐条性审计：只落摘要不落原文（记录正文默认不写入日志）。
        self.request_log.append(
            RequestLogEntry(
                url=url,
                messages_digest=prompt_hash(messages),
                model=self.model,
            )
        )

        started = time.perf_counter()
        delays: list[float] = []
        attempts = 0
        client = self._make_client()
        try:
            while True:
                attempts += 1
                error: Optional[SemanticError] = None
                try:
                    response = client.post(url, json=body, headers=headers)
                except httpx.ConnectTimeout as exc:
                    error = self._network_error(
                        E_MODEL_CONNECT_TIMEOUT, f"连接超时：{exc}", started, delays
                    )
                except (httpx.ReadTimeout, httpx.TimeoutException) as exc:
                    error = self._network_error(
                        E_MODEL_READ_TIMEOUT, f"读取响应超时：{exc}", started, delays
                    )
                except httpx.ConnectError as exc:
                    # 非超时的建连失败（拒绝 / DNS）归连接类，同策略重试（见模块注释）。
                    error = self._network_error(
                        E_MODEL_CONNECT_TIMEOUT, f"建连失败（连接被拒 / 解析失败）：{exc}", started, delays
                    )
                except httpx.HTTPError as exc:
                    error = self._network_error(
                        E_MODEL_CONNECT_TIMEOUT, f"网络错误：{exc}", started, delays
                    )
                else:
                    if response.status_code >= 500:
                        error = SemanticError(
                            E_MODEL_HTTP_5XX,
                            f"HTTP {response.status_code}",
                            http_status=response.status_code,
                        )
                    elif response.status_code >= 400:
                        # 4xx：配置或鉴权问题，不重试，直接降级。
                        raise SemanticError(
                            E_MODEL_HTTP_4XX,
                            self._redact(f"HTTP {response.status_code}，端点拒绝请求"),
                            retry_count=len(delays),
                            backoff_schedule=tuple(delays),
                            latency_ms=self._elapsed_ms(started),
                            http_status=response.status_code,
                        )
                    else:
                        return self._parse_response(
                            response,
                            attempts=attempts,
                            retry_count=len(delays),
                            backoff_schedule=tuple(delays),
                            started=started,
                        )

                if not error.retryable or attempts > self.max_retries:
                    raise SemanticError(
                        error.code,
                        error.detail,
                        retry_count=len(delays),
                        backoff_schedule=tuple(delays),
                        latency_ms=self._elapsed_ms(started),
                        http_status=error.http_status,
                    )
                delay = self.backoff_base * (2 ** (attempts - 1))
                delays.append(delay)
                self.sleep(delay)
        finally:
            client.close()

    # --- 内部 ---------------------------------------------------------------

    @staticmethod
    def _normalize_base_url(base_url: str) -> str:
        """规整基地址：去查询 / 片段 / 尾部斜杠；若已填到 ``/chat/completions`` 则回退到其前缀。

        OpenAI-compatible 的基地址约定是「到版本前缀为止」（如 ``.../v1``），
        网关再拼 ``/chat/completions``。有人会把完整端点填进 ``MODEL_BASE_URL``，
        这里统一回退，避免拼出 ``.../chat/completions/chat/completions``；
        基地址上挂查询参数属配置错误（凭据只走 Authorization 头），一律剥掉，
        防止拼出非法 URL。
        """
        base_url = (base_url or "").strip()
        if not base_url:
            return ""
        parts = urlsplit(base_url)
        base_url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")).rstrip("/")
        suffix = "/chat/completions"
        if base_url.endswith(suffix):
            base_url = base_url[: -len(suffix)].rstrip("/")
        return base_url

    def _make_client(self) -> httpx.Client:
        kwargs: dict[str, Any] = {
            # 超时双档分开配置：httpx.Timeout(connect=..., read=...)。
            "timeout": httpx.Timeout(self.read_timeout, connect=self.connect_timeout),
            "follow_redirects": False,
        }
        if self.transport is not None:
            kwargs["transport"] = self.transport
        return httpx.Client(**kwargs)

    def _network_error(
        self, code: str, detail: str, started: float, delays: list[float]
    ) -> SemanticError:
        return SemanticError(
            code,
            self._redact(detail),
            retry_count=len(delays),
            backoff_schedule=tuple(delays),
            latency_ms=self._elapsed_ms(started),
        )

    def _parse_response(
        self, response: httpx.Response, *, attempts: int, retry_count: int,
        backoff_schedule: tuple[float, ...], started: float,
    ) -> GatewayResponse:
        try:
            payload = response.json()
        except (ValueError, TypeError):
            raise SemanticError(
                E_MODEL_EMPTY_RESPONSE,
                "响应体不是合法 JSON",
                retry_count=retry_count,
                backoff_schedule=backoff_schedule,
                latency_ms=self._elapsed_ms(started),
                http_status=response.status_code,
            )
        if not isinstance(payload, dict):
            raise SemanticError(
                E_MODEL_EMPTY_RESPONSE,
                "响应体必须是 JSON 对象",
                retry_count=retry_count,
                backoff_schedule=backoff_schedule,
                latency_ms=self._elapsed_ms(started),
                http_status=response.status_code,
            )
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise SemanticError(
                E_MODEL_EMPTY_RESPONSE,
                "响应缺少 choices",
                retry_count=retry_count,
                backoff_schedule=backoff_schedule,
                latency_ms=self._elapsed_ms(started),
                http_status=response.status_code,
            )
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise SemanticError(
                E_MODEL_EMPTY_RESPONSE,
                "响应缺少 choices[0].message",
                retry_count=retry_count,
                backoff_schedule=backoff_schedule,
                latency_ms=self._elapsed_ms(started),
                http_status=response.status_code,
            )
        content = message.get("content")
        if content is None or (isinstance(content, str) and not content.strip()):
            raise SemanticError(
                E_MODEL_EMPTY_RESPONSE,
                "choices[0].message.content 为空",
                retry_count=retry_count,
                backoff_schedule=backoff_schedule,
                latency_ms=self._elapsed_ms(started),
                http_status=response.status_code,
            )
        usage = payload.get("usage")
        return GatewayResponse(
            content=content if isinstance(content, str) else str(content),
            usage=usage if isinstance(usage, dict) else {},
            response_id=str(payload.get("id", "")),
            model=str(payload.get("model", "")),
            finish_reason=str(choices[0].get("finish_reason", "")),
            http_status=response.status_code,
            latency_ms=self._elapsed_ms(started),
            retry_count=retry_count,
            backoff_schedule=backoff_schedule,
            attempts=attempts,
        )

    def _redact(self, text: str) -> str:
        """错误文本一律脱敏：api_key 等敏感值绝不回显。"""
        return config.redact(text, self.api_key)

    @staticmethod
    def _elapsed_ms(started: float) -> float:
        return (time.perf_counter() - started) * 1000.0