"""任务 6：EMR 正式接口读 + 六类失败路径 + 失败时保留上次结果。

替身口径：本环境无真实 EMR 实例，用 httpx MockTransport 注入验证——
替身只是**测试数据层**；产品代码保留真实协议边界（断言出站请求的
URL / 查询参数 / Authorization 头形态）。
"""

from __future__ import annotations

import json

import httpx
import pytest

from core_system_check.adapters.emr_api import EmrApiAdapter

TOKEN = "SECRET-EMR-TOKEN-DO-NOT-ECHO"
BASE = "https://emr.internal.example"


def _row(record_id="RD-001", **over):
    row = {
        "record_id": record_id,
        "inpatient_no": "IP-2026-0001",
        "ward_code": "WARD01",
        "record_type": "round",
        "occurred_at": "2026-03-02T08:30:00",
        "staff_id": "10023",
        "staff_name": "张伟",
        "staff_title": "主任医师",
        "text": "查房记录：患者一般情况可。",
    }
    row.update(over)
    return row


def _transport(status=200, body=None, exc=None):
    """构造 MockTransport；exc 非空时直接抛出（模拟超时 / 连不上）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if exc is not None:
            raise exc
        return httpx.Response(status, json=body if body is not None else {"records": []})

    return httpx.MockTransport(handler)


def _adapter(transport=None, **kwargs) -> EmrApiAdapter:
    return EmrApiAdapter(
        base_url=BASE, token=TOKEN, transport=transport or _transport(), **kwargs
    )


# ---------------------------------------------------------------------------
# 成功路径：逐字段映射为 ExecutionRecord
# ---------------------------------------------------------------------------


def test_success_maps_records_field_by_field():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        return httpx.Response(
            200,
            json={
                "records": [
                    _row(),
                    _row("RD-002", occurred_at="2026-03-04 08", text="拟明日查房：已排班，尚未执行。"),
                ]
            },
        )

    adapter = _adapter(httpx.MockTransport(handler))
    result = adapter.fetch_records("WARD01", "2026-03")

    # 真实协议边界：端点 / 查询参数 / Bearer 头
    assert captured["url"].startswith(f"{BASE}/api/v1/ward-records?")
    assert "ward_code=WARD01" in captured["url"]
    assert "period=2026-03" in captured["url"]
    assert "types=round%2Cconsult%2Cpreop_discussion%2Ccritical_value" in captured["url"]
    assert captured["auth"] == f"Bearer {TOKEN}"

    assert result.carried_over is False
    assert result.errors == []
    assert len(result.data) == 2
    first = result.data[0]
    assert first.record_id == "RD-001"
    assert first.inpatient_no == "IP-2026-0001"
    assert first.ward_code == "WARD01"
    assert first.record_type == "round"
    assert (first.occurred_at.year, first.occurred_at.month, first.occurred_at.day) == (2026, 3, 2)
    assert (first.occurred_at.hour, first.occurred_at.minute) == (8, 30)
    assert first.minute_precision is True
    assert first.staff_id == "10023"
    assert first.staff_name == "张伟"
    assert first.staff_title == "主任医师"
    assert first.text.startswith("查房记录")
    assert "WARD01" in first.source_file and "2026-03" in first.source_file
    assert first.source_line == 1

    second = result.data[1]
    assert second.minute_precision is False  # 只到小时
    assert second.needs_semantic is True  # 计划性表述交语义通道
    assert second.source_line == 2


def test_missing_record_id_row_goes_to_error_list_not_batch():
    body = {"records": [_row("RD-001"), {"inpatient_no": "IP-9", "occurred_at": "2026-03-02T08:30"}]}
    result = _adapter(_transport(body=body)).fetch_records("WARD01", "2026-03")
    assert len(result.data) == 1
    assert len(result.errors) == 1
    assert result.errors[0].code == "E_FIELD_MISSING"
    assert "record_id" in result.errors[0].detail
    assert result.partial_failure is True


# ---------------------------------------------------------------------------
# 六类失败路径：各自独立错误码
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status,expected_code",
    [
        (401, "E_HTTP_401"),
        (403, "E_HTTP_403"),
        (404, "E_HTTP_404"),
        (500, "E_HTTP_5XX"),
        (502, "E_HTTP_5XX"),
    ],
)
def test_http_failure_paths_have_distinct_codes(status, expected_code):
    result = _adapter(_transport(status=status)).fetch_records("WARD01", "2026-03")
    assert result.data == []
    assert [e.code for e in result.errors] == [expected_code]


def test_token_unset_is_401_without_request():
    """凭据位未配 → E_HTTP_401，且根本不发起请求。"""
    called = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        called["n"] += 1
        return httpx.Response(200, json={"records": []})

    adapter = EmrApiAdapter(base_url=BASE, token=None, transport=httpx.MockTransport(handler))
    import os

    saved = os.environ.pop("EMR_API_TOKEN", None)
    try:
        result = adapter.fetch_records("WARD01", "2026-03")
    finally:
        if saved is not None:
            os.environ["EMR_API_TOKEN"] = saved
    assert called["n"] == 0
    assert [e.code for e in result.errors] == ["E_HTTP_401"]
    assert "EMR_API_TOKEN" in result.errors[0].detail


@pytest.mark.parametrize(
    "exc,expected_code",
    [
        (httpx.ConnectTimeout("connect timed out"), "E_TIMEOUT_CONNECT"),
        (httpx.ReadTimeout("read timed out"), "E_TIMEOUT_READ"),
    ],
)
def test_timeout_paths_split_connect_and_read(exc, expected_code):
    result = _adapter(_transport(exc=exc)).fetch_records("WARD01", "2026-03")
    assert [e.code for e in result.errors] == [expected_code]


def test_unreachable_network():
    result = _adapter(_transport(exc=httpx.ConnectError("refused"))).fetch_records(
        "WARD01", "2026-03"
    )
    assert [e.code for e in result.errors] == ["E_NET_UNREACHABLE"]


def test_response_missing_required_field_code():
    """响应 JSON 缺 records / 行缺必填字段 → E_FIELD_MISSING（第六类）。"""
    result = _adapter(_transport(body={"data": []})).fetch_records("WARD01", "2026-03")
    assert [e.code for e in result.errors] == ["E_FIELD_MISSING"]

    result2 = _adapter(_transport(body={"records": [{"ward_code": "WARD01"}]})).fetch_records(
        "WARD01", "2026-03"
    )
    assert [e.code for e in result2.errors] == ["E_FIELD_MISSING"]
    assert "record_id" in result2.errors[0].detail


# ---------------------------------------------------------------------------
# 错误信息不回显令牌
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "transport",
    [
        _transport(status=500),
        _transport(status=401),
        _transport(exc=httpx.ConnectTimeout("timeout")),
        _transport(exc=httpx.ConnectError("refused")),
        _transport(body={"records": [{"occurred_at": "bad"}]}),
    ],
)
def test_error_text_never_contains_token(transport):
    result = _adapter(transport).fetch_records("WARD01", "2026-03")
    blob = json.dumps([e.as_row() for e in result.errors], ensure_ascii=False) + str(result.summary())
    assert TOKEN not in blob
    assert "Bearer" not in blob


# ---------------------------------------------------------------------------
# 失败时保留上次结果（沿用上次结果 + 重试入口）
# ---------------------------------------------------------------------------


def test_failure_keeps_previous_result_and_marks_stale():
    state = {"fail": False, "extra": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["fail"]:
            return httpx.Response(503, json={"error": "upstream boom"})
        rows = [_row()] + ([_row("RD-003")] if state["extra"] else [])
        return httpx.Response(200, json={"records": rows})

    adapter = _adapter(httpx.MockTransport(handler))
    first = adapter.fetch_records("WARD01", "2026-03")
    assert first.carried_over is False and len(first.data) == 1

    # 下一次取数失败：上一批结论仍在，返回带「沿用上次结果」标记
    state["fail"] = True
    second = adapter.fetch_records("WARD01", "2026-03")
    assert second.carried_over is True
    assert [r.record_id for r in second.data] == ["RD-001"]
    assert second.summary()["carried_over_text"] == "沿用上次结果"
    assert [e.code for e in second.errors] == ["E_HTTP_5XX"]

    # 重试入口：再次调用 fetch（语义即重试），成功后恢复
    state["fail"] = False
    state["extra"] = True
    third = adapter.fetch_records("WARD01", "2026-03")
    assert third.carried_over is False
    assert len(third.data) == 2


def test_cache_file_persists_across_instances(tmp_path):
    cache_file = tmp_path / "last_good.json"
    a = _adapter(_transport(body={"records": [_row("RD-C1")]}), cache_path=cache_file)
    assert len(a.fetch_records("WARD01", "2026-03").data) == 1
    assert cache_file.exists()

    # 新实例（模拟进程重启）只带缓存路径，无内存历史：失败也能沿用上次结果
    b = EmrApiAdapter(base_url=BASE, token=TOKEN, transport=_transport(status=500), cache_path=cache_file)
    result = b.fetch_records("WARD01", "2026-03")
    assert result.carried_over is True
    assert [r.record_id for r in result.data] == ["RD-C1"]
    # 缓存文件不得含令牌
    assert TOKEN not in cache_file.read_text(encoding="utf-8")


def test_no_previous_result_yields_empty_data_with_errors():
    """从未成功过时：失败只交付错误清单，不伪造数据。"""
    result = _adapter(_transport(status=500)).fetch_records("WARD99", "2026-03")
    assert result.data == []
    assert result.carried_over is False
    assert len(result.errors) == 1