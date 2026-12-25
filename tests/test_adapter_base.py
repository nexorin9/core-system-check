"""任务 22：适配层底座的可复核断言。

覆盖：三个内部数据类的字段与类型约束（必填非空）、OperationEvent 与金标准
input.operations 字段对齐、ExecutionAdapter 协议三方法签名固定（inspect 断言）、
统一错误码表无重复码且每项有 meaning 与 action、FetchResult 的「沿用上次结果」摘要。
"""

from __future__ import annotations

import inspect
import json
import pathlib
from datetime import datetime

import pytest

from core_system_check.adapters.base import (
    KIND_DUTY_SLOTS,
    KIND_OPERATIONS,
    KIND_RECORDS,
    DutySlot,
    ExecutionAdapter,
    ExecutionRecord,
    FetchResult,
    OperationEvent,
    RowError,
)
from core_system_check.errors import ERROR_CODES, all_codes, meaning, action

GOLD_CASES = pathlib.Path(__file__).resolve().parent / "gold" / "cases"


def _record(**over) -> ExecutionRecord:
    base = dict(
        record_id="R-1",
        inpatient_no="IP-1",
        ward_code="WARD01",
        record_type="查房",
        occurred_at=datetime(2026, 3, 2, 8, 30),
        staff_id="10023",
        staff_name="张伟",
        staff_title="主任医师",
        text="查房记录",
        source_file="f.csv",
        source_line=4,
    )
    base.update(over)
    return ExecutionRecord(**base)


def _slot(**over) -> DutySlot:
    from datetime import date

    base = dict(
        ward_code="WARD01",
        day=date(2026, 3, 2),
        staff_id="10023",
        staff_name="张伟",
        staff_level="高",
        is_workday=True,
        shift="白班",
        source_file="r.csv",
        source_line=2,
    )
    base.update(over)
    return DutySlot(**base)


def _operation(**over) -> OperationEvent:
    base = dict(
        operation_no="OP-1",
        staff_id="10023",
        started_at=datetime(2026, 3, 11, 9, 0),
        ended_at=datetime(2026, 3, 11, 11, 30),
        is_emergency=False,
        source_file="his",
        source_line=1,
    )
    base.update(over)
    return OperationEvent(**base)


# ---------------------------------------------------------------------------
# 数据类字段与类型约束
# ---------------------------------------------------------------------------


def test_execution_record_required_non_empty():
    """record_id / ward_code 必填非空；类型错位拒绝。"""
    with pytest.raises(ValueError):
        _record(record_id="  ")
    with pytest.raises(ValueError):
        _record(ward_code="")
    with pytest.raises(TypeError):
        _record(occurred_at="2026-03-02 08:30")  # 必须是 datetime，不接受裸字符串
    with pytest.raises(ValueError):
        _record(source_line=-1)


def test_execution_record_minute_precision_flag():
    """时间精度标记齐全：minute_precision 必须是 bool。"""
    assert _record().minute_precision is True
    assert _record(minute_precision=False).minute_precision is False
    with pytest.raises(TypeError):
        _record(minute_precision="yes")


def test_duty_slot_required_and_types():
    with pytest.raises(ValueError):
        _slot(staff_id="")
    with pytest.raises(TypeError):
        _slot(is_workday="是")
    with pytest.raises(TypeError):
        _slot(day="2026-03-02")


def test_duty_slot_level_not_forced():
    """缺级别列时 staff_level 允许为空串，但不得被伪造为某个默认级别。"""
    slot = _slot(staff_level="")
    assert slot.staff_level == ""
    assert slot.staff_level not in {"高", "中", "低", "未知"}


def test_operation_event_fields_and_validation():
    op = _operation()
    assert op.operation_no == "OP-1"
    assert op.staff_id == "10023"
    assert op.is_emergency is False
    assert op.source_file == "his"
    assert op.source_line == 1
    with pytest.raises(ValueError):
        _operation(operation_no="")
    with pytest.raises(ValueError):
        _operation(staff_id="  ")
    with pytest.raises(TypeError):
        _operation(started_at="2026-03-11 09:00")
    with pytest.raises(TypeError):
        _operation(is_emergency=1)
    with pytest.raises(ValueError):
        _operation(ended_at=datetime(2026, 3, 10, 8, 0))  # 早于 started_at


def test_operation_event_aligns_with_gold_input():
    """OperationEvent 字段与金标准 input.operations 对齐。"""
    gold = json.loads(
        (GOLD_CASES / "S5_preop_critical_value.json").read_text(encoding="utf-8")
    )
    op_input = gold["cases"][0]["input"]["operations"][0]
    expected_keys = {"operation_no", "staff_id", "started_at", "ended_at", "is_emergency"}
    assert expected_keys <= set(op_input.keys())
    fields = {f.name for f in OperationEvent.__dataclass_fields__.values()}
    assert expected_keys <= fields
    # 金标准的时间是字符串，内部结构解析后必须是 datetime（同 file_drop.parse_time 口径）
    from core_system_check.adapters.file_drop import parse_time

    started, minute = parse_time(op_input["started_at"])
    op = _operation(started_at=started, ended_at=parse_time(op_input["ended_at"])[0])
    assert op.minute_precision is minute


# ---------------------------------------------------------------------------
# 适配协议：三方法签名固定（inspect 断言）
# ---------------------------------------------------------------------------


def test_adapter_protocol_signatures_fixed():
    sig_records = inspect.signature(ExecutionAdapter.fetch_records)
    assert list(sig_records.parameters) == ["self", "ward_code", "period"]
    sig_slots = inspect.signature(ExecutionAdapter.fetch_duty_slots)
    assert list(sig_slots.parameters) == ["self", "ward_code", "period"]
    sig_ops = inspect.signature(ExecutionAdapter.fetch_operations)
    assert list(sig_ops.parameters) == ["self", "period_start", "period_end"]
    # 返回类型标注统一为 FetchResult
    for sig in (sig_records, sig_slots, sig_ops):
        assert sig.return_annotation in (FetchResult, "FetchResult")


def test_adapter_is_structural_protocol():
    """实现三方法的类无需继承即合规（Protocol 结构化）。"""

    class Dummy:
        def fetch_records(self, ward_code: str, period: str) -> FetchResult:
            return FetchResult(kind=KIND_RECORDS)

        def fetch_duty_slots(self, ward_code: str, period: str) -> FetchResult:
            return FetchResult(kind=KIND_DUTY_SLOTS)

        def fetch_operations(self, period_start: datetime, period_end: datetime) -> FetchResult:
            return FetchResult(kind=KIND_OPERATIONS)

    assert isinstance(Dummy(), ExecutionAdapter)


# ---------------------------------------------------------------------------
# 统一错误码表
# ---------------------------------------------------------------------------


def test_error_codes_no_duplicates():
    codes = all_codes()
    assert len(codes) == len(set(codes)), "错误码表出现重复码"
    base_codes = [item.code for item in ERROR_CODES]
    assert len(base_codes) == len(set(base_codes))


def test_every_code_has_meaning_and_action():
    from core_system_check.errors import _BY_CODE

    for code, item in _BY_CODE.items():
        assert item.meaning.strip(), f"{code} 缺 meaning"
        assert item.action.strip(), f"{code} 缺 action（中文处置提示）"
        assert meaning(code) and action(code)


def test_task22_ten_categories_present():
    """任务 22 要求的 10 类网络/权限/HTTP 错误码齐全。"""
    required = {
        "E_NET_UNREACHABLE",
        "E_NO_PERMISSION",
        "E_FIELD_MISSING",
        "E_HTTP_401",
        "E_HTTP_403",
        "E_HTTP_404",
        "E_HTTP_5XX",
        "E_TIMEOUT",
        "E_TIMEOUT_CONNECT",
        "E_TIMEOUT_READ",
        # 已有码（编码错 / 缺列类）不得丢失
        "E_ENCODING",
        "E_UNKNOWN_COLUMN",
        "E_PARSE_MISSING_COLUMN",
    }
    assert required <= set(all_codes())


# ---------------------------------------------------------------------------
# FetchResult：统一返回结构与「沿用上次结果」摘要
# ---------------------------------------------------------------------------


def test_fetch_result_summary_carries_stale_marker():
    result = FetchResult(
        kind=KIND_RECORDS,
        data=[_record()],
        errors=[RowError(source_file="emr", line_no=0, code="E_HTTP_5XX", detail="502")],
        carried_over=True,
    )
    summary = result.summary()
    assert summary["carried_over"] is True
    assert summary["carried_over_text"] == "沿用上次结果"
    assert summary["ok_count"] == 1
    assert summary["failed_lines"] == 1


def test_fetch_result_partial_failure_clause_list():
    result = FetchResult(
        kind=KIND_RECORDS,
        partial_failure=True,
        affected_clauses=("CS-R03", "CS-R04"),
    )
    summary = result.summary()
    assert summary["partial_failure"] is True
    assert summary["affected_clauses"] == ["CS-R03", "CS-R04"]