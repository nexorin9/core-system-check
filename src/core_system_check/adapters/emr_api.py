"""EMR 正式接口读（spec §2 ① / §7 ①）。

``GET {emr_base_url}/api/v1/ward-records?ward_code=&period=&types=round,consult,preop_discussion,critical_value``
认证：``Authorization: Bearer $EMR_API_TOKEN``（凭据位从环境变量读，绝不硬编码、绝不回显）。

六类失败路径（各自独立错误码，统一进错误清单，不抛异常中断整批）：

1. 401 —— 凭据位未配或令牌失效 → ``E_HTTP_401``
2. 403 —— 只读账号无权限 → ``E_HTTP_403``
3. 404 —— 病区代码错等 → ``E_HTTP_404``
4. 5xx —— 服务端内部错误 → ``E_HTTP_5XX``
5. 超时 —— 连接 / 读分开 → ``E_TIMEOUT_CONNECT`` / ``E_TIMEOUT_READ``
6. 返回缺字段 —— 响应 JSON 缺 record_id 等必填字段 → ``E_FIELD_MISSING``

**失败时保留上次结果**：成功取数写入 :class:`~core_system_check.adapters.cache.ResultCache`
（内存 + 可选 JSON 缓存文件，路径可注入）；失败时返回上次成功数据并带
``carried_over=True``（「沿用上次结果」标记），**不覆盖上一批结论**；
重试入口即再次调用 fetch。

测试口径：本环境无真实 EMR 实例，用 httpx ``MockTransport`` 注入验证——
替身只是**测试数据层**，产品代码保留真实协议边界（真实网络、真实凭据位、真实字段规范）。
"""

from __future__ import annotations

import pathlib
from typing import Any, Optional

import httpx

from core_system_check import config
from core_system_check.adapters.base import (
    KIND_DUTY_SLOTS,
    KIND_OPERATIONS,
    KIND_RECORDS,
    FetchResult,
    RowError,
)
from core_system_check.adapters.cache import ResultCache
from core_system_check.adapters.file_drop import _plan_marker, parse_time

#: 接口契约：必填字段（响应行缺任一 → E_FIELD_MISSING，不猜默认值）
EMR_REQUIRED_FIELDS = ("record_id", "ward_code", "occurred_at")

#: 取数类型（spec §2 ① 固定四种）
RECORD_TYPES = "round,consult,preop_discussion,critical_value"


def _source_tag(ward_code: str, period: str) -> str:
    return f"emr_api:/api/v1/ward-records?ward_code={ward_code}&period={period}"


class EmrApiAdapter:
    """EMR 正式接口适配器（实现 ExecutionAdapter 协议三方法）。"""

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        transport: Optional[httpx.BaseTransport] = None,
        cache_path: Optional[str | pathlib.Path] = None,
        timeout: float = 10.0,
    ) -> None:
        # 凭据位：注入优先，其次环境变量；缺失为 None（失败路径给 E_HTTP_401）
        self._base_url = (base_url if base_url is not None else config.emr_base_url() or "").rstrip("/")
        self._token = token if token is not None else config.emr_api_token()
        self._transport = transport
        self._timeout = timeout
        self._cache = ResultCache(cache_path)
        self._client: Optional[httpx.Client] = None

    # -- 协议方法 ---------------------------------------------------------------

    def fetch_records(self, ward_code: str, period: str) -> FetchResult:
        source = _source_tag(ward_code, period)
        errors: list[RowError] = []
        rows: Optional[list[dict[str, Any]]] = None

        if not self._base_url:
            errors.append(
                RowError(source, 0, "E_NET_UNREACHABLE", "凭据位未配：EMR_BASE_URL 缺失，无法发起请求")
            )
        elif not self._token:
            # 凭据位未配 → 401 语义（spec §7：401/403 = 凭据位未配 / 只读账号无权限）
            errors.append(
                RowError(source, 0, "E_HTTP_401", "凭据位未配：EMR_API_TOKEN 缺失或为空，未发起请求")
            )
        else:
            try:
                rows = self._request(ward_code, period)
            except _ApiFailure as failure:
                errors.append(RowError(source, 0, failure.code, failure.detail))

        if rows is None:
            return self._stale_or_empty(KIND_RECORDS, ward_code, period, source, errors)

        records, row_errors = self._map_rows(rows, ward_code, period, source)
        errors.extend(row_errors)
        if row_errors:
            # 有坏行：部分失败，但不覆盖上一批（成功行照常交付）
            result = FetchResult(
                kind=KIND_RECORDS,
                data=records,
                errors=errors,
                source_file=source,
                partial_failure=True,
            )
            if records:
                self._cache.save(KIND_RECORDS, ward_code, period, records)
            return result
        if not records:
            errors.append(RowError(source, 0, "E_FIELD_MISSING", "响应 records 为空列表"))
            return self._stale_or_empty(KIND_RECORDS, ward_code, period, source, errors)

        self._cache.save(KIND_RECORDS, ward_code, period, records)
        return FetchResult(
            kind=KIND_RECORDS, data=records, errors=[], source_file=source
        )

    def fetch_duty_slots(self, ward_code: str, period: str) -> FetchResult:
        """EMR 正式接口不提供排班数据（排班走 HIS 视图或文件投递）。"""
        return FetchResult(
            kind=KIND_DUTY_SLOTS,
            errors=[
                RowError(
                    _source_tag(ward_code, period),
                    0,
                    "E_SOURCE_UNSUPPORTED",
                    "EMR 正式接口不提供排班槽位，请改用 HIS 视图或文件投递",
                )
            ],
            source_file=_source_tag(ward_code, period),
        )

    def fetch_operations(self, period_start, period_end) -> FetchResult:
        """EMR 正式接口不提供手术事件（types 契约里没有 operation）。"""
        return FetchResult(
            kind=KIND_OPERATIONS,
            errors=[
                RowError(
                    "emr_api:/api/v1/ward-records",
                    0,
                    "E_SOURCE_UNSUPPORTED",
                    "EMR 正式接口不提供手术事件，请改用 HIS 视图（HIS_PKG_OPERATION）",
                )
            ],
            source_file="emr_api:/api/v1/ward-records",
        )

    # -- 内部 -------------------------------------------------------------------

    def _client_or_none(self) -> httpx.Client:
        if self._client is None:
            kwargs: dict[str, Any] = {"timeout": self._timeout}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._client = httpx.Client(**kwargs)
        return self._client

    def _request(self, ward_code: str, period: str) -> list[dict[str, Any]]:
        """发起一次 GET；把一切失败收敛为 _ApiFailure（带错误码，不含敏感值）。"""
        url = f"{self._base_url}/api/v1/ward-records"
        try:
            response = self._client_or_none().get(
                url,
                params={"ward_code": ward_code, "period": period, "types": RECORD_TYPES},
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except httpx.ConnectTimeout as exc:
            raise _ApiFailure("E_TIMEOUT_CONNECT", f"连接 EMR 接口超时：{config.redact(str(exc))}") from exc
        except httpx.ReadTimeout as exc:
            raise _ApiFailure("E_TIMEOUT_READ", f"读取 EMR 接口响应超时：{config.redact(str(exc))}") from exc
        except httpx.TimeoutException as exc:
            raise _ApiFailure("E_TIMEOUT", f"EMR 接口请求超时：{config.redact(str(exc))}") from exc
        except httpx.HTTPError as exc:
            raise _ApiFailure(
                "E_NET_UNREACHABLE", f"连不上 EMR 接口：{config.redact(str(exc))}"
            ) from exc

        status = response.status_code
        if status == 401:
            raise _ApiFailure("E_HTTP_401", "EMR 接口返回 401：凭据位未配或令牌失效")
        if status == 403:
            raise _ApiFailure("E_HTTP_403", "EMR 接口返回 403：只读账号无该病区/接口权限")
        if status == 404:
            raise _ApiFailure("E_HTTP_404", f"EMR 接口返回 404：病区代码「{ward_code}」或路径不存在")
        if status >= 500:
            raise _ApiFailure("E_HTTP_5XX", f"EMR 接口返回 {status}：服务端内部错误")
        if not (200 <= status < 300):
            raise _ApiFailure(
                "E_HTTP_BAD_STATUS", f"EMR 接口返回未列于失败路径表的状态码 {status}"
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise _ApiFailure("E_FIELD_MISSING", f"响应不是合法 JSON：{exc}") from exc
        if isinstance(payload, dict):
            rows = payload.get("records")
            if rows is None:
                raise _ApiFailure("E_FIELD_MISSING", "响应 JSON 缺 records 列表")
        elif isinstance(payload, list):
            rows = payload
        else:
            raise _ApiFailure("E_FIELD_MISSING", f"响应 JSON 结构不符（{type(payload).__name__}）")
        if not isinstance(rows, list):
            raise _ApiFailure("E_FIELD_MISSING", "records 不是列表")
        return rows

    def _map_rows(
        self, rows: list[Any], ward_code: str, period: str, source: str
    ) -> tuple[list, list[RowError]]:
        """响应行 → ExecutionRecord（逐字段映射 + 必填校验 + 时间精度判定）。"""
        from core_system_check.adapters.base import ExecutionRecord

        records: list[ExecutionRecord] = []
        errors: list[RowError] = []
        for index, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                errors.append(
                    RowError(source, index, "E_FIELD_MISSING", f"第 {index} 行不是 JSON 对象")
                )
                continue
            missing = [field for field in EMR_REQUIRED_FIELDS if not str(row.get(field) or "").strip()]
            if missing:
                errors.append(
                    RowError(
                        source,
                        index,
                        "E_FIELD_MISSING",
                        f"响应行缺必填字段：{', '.join(missing)}",
                        raw=str(row)[:200],
                    )
                )
                continue
            try:
                occurred_at, minute_precision = parse_time(str(row["occurred_at"]))
            except ValueError as exc:
                errors.append(
                    RowError(
                        source,
                        index,
                        "E_PARSE_BAD_TIME",
                        f"occurred_at 无法解析：{exc}",
                        raw=str(row)[:200],
                    )
                )
                continue
            if occurred_at.tzinfo is not None:
                # 院内时间戳按本地时区理解；统一去 tz 后与文件投递路同型（conformance 才可比）
                occurred_at = occurred_at.astimezone().replace(tzinfo=None)
            text = str(row.get("text") or "")
            marker = _plan_marker(text)
            records.append(
                ExecutionRecord(
                    record_id=str(row["record_id"]),
                    inpatient_no=str(row.get("inpatient_no") or ""),
                    ward_code=str(row.get("ward_code") or ward_code),
                    record_type=str(row.get("record_type") or ""),
                    occurred_at=occurred_at,
                    staff_id=str(row.get("staff_id") or ""),
                    staff_name=str(row.get("staff_name") or ""),
                    staff_title=str(row.get("staff_title") or ""),
                    text=text,
                    source_file=source,
                    source_line=index,
                    minute_precision=minute_precision,
                    needs_semantic=bool(marker),
                    semantic_hint=marker,
                )
            )
        return records, errors

    def _stale_or_empty(
        self, kind: str, ward_code: str, period: str, source: str, errors: list[RowError]
    ) -> FetchResult:
        """失败路径：有上次成功结果则沿用（carried_over），没有则交付空数据 + 错误清单。"""
        cached = self._cache.load(kind, ward_code, period)
        if cached:
            return FetchResult(
                kind=kind, data=cached, errors=errors, source_file=source, carried_over=True
            )
        return FetchResult(kind=kind, data=[], errors=errors, source_file=source)


class _ApiFailure(Exception):
    """带错误码的接口失败（内部用；detail 已经过 redact，不含令牌/DSN 明文）。"""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code} {detail}")