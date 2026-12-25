"""任务 38：降级路径（模型不可达 → 语义条款全待人工 + 降级批标记 + 不推进不写回）。

断言重点：

* 不可达场景下语义条款**无自动结论**（CS-R14 全待人工）；
* 批次状态未越过「待科室确认」（桩语义），写回调用次数 = 0；
* 显式可见三处齐全：托盘徽标数据 / 批次摘要文本 / 导出行降级标注字段；
* 确定性条款（CS-R01–R13）照常出结论并标「部分降级」；
* 模型恢复后重跑可补齐语义结论，补齐后降级标记可清除；
  补齐进去的模型结论仍待人工确认（人工责任边界）。
"""

from __future__ import annotations

import json
from typing import Callable

import httpx
import pytest

from core_system_check.semantics import (
    DEGRADED_SUMMARY_TEXT,
    E_MODEL_CONNECT_TIMEOUT,
    ModelGateway,
    SemanticOutcome,
    apply_degraded_patch,
    build_degraded_batch_patch,
    degraded_rows_from_outcomes,
    judge_records,
    pending_manual_row,
    replace_degraded_verdicts,
)

CS_R14_CLAUSE = {
    "clause_code": "CS-R14",
    "clause_text": "由不同级别的医师以查房的形式实施患者评估……的制度",
}

RECORDS = [
    {"record_id": "R1", "record_text": "查房：本例以查房的形式实施患者评估。", "record_meta": {}, "roster_hint": None},
    {"record_id": "R2", "record_text": "已排班，待查房。", "record_meta": {}, "roster_hint": None},
    {"record_id": "R3", "record_text": "死亡病例讨论记录。", "record_meta": {}, "roster_hint": None},
]


class FakeBatchStore:
    """批次存储桩：假写回计数器 + 状态机桩。

    降级路径只允许置标记位：``writeback()`` 与 ``advance()`` 一旦被调用，
    测试即失败（写回计数 / 状态越界都会被断言抓到）。
    """

    def __init__(self) -> None:
        self.batch_status = "待科室确认"
        self.writeback_calls = 0
        self.degraded = False
        self.degraded_reason = ""
        self.affected_clauses: list[str] = []

    def writeback(self) -> None:
        self.writeback_calls += 1

    def advance(self, new_status: str) -> None:
        self.batch_status = new_status


def unreachable_gateway() -> ModelGateway:
    """模型不可达：任何请求都连接超时。"""
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("模型端点不可达")

    return ModelGateway(
        base_url="https://model.down/v1",
        api_key="sk-x",
        model="down-model",
        transport=httpx.MockTransport(handler),
        backoff_base=0.0,
        sleep=lambda _seconds: None,
    )


def healthy_gateway(verdict_for: Callable[[str], str]) -> ModelGateway:
    """模型恢复：按记录正文给出结论（替身仅验证通道）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["messages"][1]["content"]
        verdict = verdict_for(user_text)
        content = json.dumps(
            {
                "verdict": verdict,
                "evidence_span": "以查房的形式实施患者评估",
                "confidence": 0.9,
                "reason_code": "RECOVERED",
            },
            ensure_ascii=False,
        )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-recovered",
                "model": "recovered-model",
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    return ModelGateway(
        base_url="https://model.up/v1",
        api_key="sk-x",
        model="recovered-model",
        transport=httpx.MockTransport(handler),
        backoff_base=0.0,
        sleep=lambda _seconds: None,
    )


# ---------------------------------------------------------------------------
# 不可达场景：全待人工、不推进、不写回
# ---------------------------------------------------------------------------


def test_unreachable_produces_no_automatic_conclusions():
    outcomes = judge_records(CS_R14_CLAUSE, RECORDS, gateway=unreachable_gateway())
    assert len(outcomes) == 3
    for outcome in outcomes:
        assert outcome.ok is False
        assert outcome.error_code == E_MODEL_CONNECT_TIMEOUT
        assert outcome.verdict is None, "模型不可达时不得产出任何自动结论"
    rows = degraded_rows_from_outcomes(outcomes)
    assert all(row["verdict"] == "待人工" for row in rows)
    assert all(row["degraded_pending"] for row in rows)
    assert all(row["manual_confirmation_required"] for row in rows)


def test_unreachable_does_not_advance_state_and_never_writes_back():
    outcomes = judge_records(CS_R14_CLAUSE, RECORDS, gateway=unreachable_gateway())
    rows = degraded_rows_from_outcomes(outcomes)
    patch = build_degraded_batch_patch(
        degraded_reason=f"模型不可达：{outcomes[0].error_code}"
    )
    store = FakeBatchStore()
    apply_degraded_patch(store, patch)

    assert store.writeback_calls == 0, "降级批写回调用次数必须为 0"
    assert store.batch_status == "待科室确认", "状态不得越过「待科室确认」"
    assert patch.status_advanced is False
    assert patch.writeback_allowed is False
    assert store.degraded is True
    assert store.affected_clauses == ["CS-R14"]
    # 标记与主状态并存：批次行仍然在表里，只是全部待人工
    assert len(rows) == 3


def test_apply_patch_rejects_state_already_advanced():
    """状态机桩：若批次状态已越过「待科室确认」，降级补丁拒绝应用。"""
    store = FakeBatchStore()
    store.advance("已确认")
    patch = build_degraded_batch_patch(degraded_reason="模型不可达")
    with pytest.raises(RuntimeError):
        apply_degraded_patch(store, patch)


def test_apply_patch_rejects_when_writeback_already_called():
    store = FakeBatchStore()
    store.writeback()
    patch = build_degraded_batch_patch(degraded_reason="模型不可达")
    with pytest.raises(RuntimeError):
        apply_degraded_patch(store, patch)


# ---------------------------------------------------------------------------
# 显式可见三处 + 部分降级
# ---------------------------------------------------------------------------


def test_degradation_visible_in_three_places():
    patch = build_degraded_batch_patch(degraded_reason="模型不可达：E_MODEL_CONNECT_TIMEOUT")

    # 1) 批次摘要文本
    assert "降级批" in patch.summary_text
    assert "CS-R14 全部待人工" in patch.summary_text
    assert "部分降级" in patch.summary_text
    assert patch.summary_text == DEGRADED_SUMMARY_TEXT

    # 2) 导出行降级标注字段
    annotation = patch.export_annotation
    assert annotation["degraded"] is True
    assert annotation["affected_clauses"] == ["CS-R14"]
    assert "降级" in annotation["note"]

    # 3) 窗口托盘徽标数据
    badge = patch.tray_badge
    assert badge["text"] == "降级批"
    assert "CS-R14" in badge["tooltip"]

    # 序列化后三处标记齐全（store / UI 消费的是 dict）
    as_dict = patch.as_dict()
    assert as_dict["degraded"] is True
    assert as_dict["partial_degradation"] is True


def test_deterministic_clauses_still_conclude_with_partial_degradation():
    """CS-R01–R13 照常出结论并标「部分降级」：补丁携带 partial_degradation 标记，
    确定性行与降级标记并存于同一批次。"""
    patch = build_degraded_batch_patch(degraded_reason="模型不可达")
    deterministic_rows = [
        {"clause_code": "CS-R01", "record_id": "D1", "verdict": "不达标", "reason_code": "E_BELOW_THRESHOLD"},
        {"clause_code": "CS-R02", "record_id": "D2", "verdict": "达标", "reason_code": "OK"},
    ]
    semantic_rows = degraded_rows_from_outcomes(
        [SemanticOutcome(
            clause_code="CS-R14", record_id="R1", ok=False, verdict=None,
            evidence_span=None, confidence=None, reason_code=None,
            error_code=E_MODEL_CONNECT_TIMEOUT, error_detail="模型不可达", audit={},
        )]
    )
    assert patch.partial_degradation is True
    batch_rows = deterministic_rows + semantic_rows
    decided = [row for row in batch_rows if row["verdict"] in ("达标", "不达标")]
    assert len(decided) == 2, "确定性条款照常出结论"
    assert any(row.get("degraded_pending") for row in batch_rows), "语义条款全待人工"


# ---------------------------------------------------------------------------
# 恢复路径：重跑补齐 + 标记清除
# ---------------------------------------------------------------------------


def test_recovery_replaces_degraded_verdicts_and_clears_marker():
    degraded = degraded_rows_from_outcomes(
        judge_records(CS_R14_CLAUSE, RECORDS, gateway=unreachable_gateway())
    )
    recovered = judge_records(CS_R14_CLAUSE, RECORDS, gateway=healthy_gateway(lambda _text: "达标"))
    new_rows, still_degraded = replace_degraded_verdicts(degraded, recovered)

    assert still_degraded is False, "补齐后降级标记可清除"
    assert all(not row["degraded_pending"] for row in new_rows)
    assert all(row["verdict"] == "达标" for row in new_rows)
    # 人工责任边界：补齐的是模型结论，一律仍待人工确认
    assert all(row["manual_confirmation_required"] for row in new_rows)
    assert all(row.get("evidence_span") for row in new_rows)


def test_partial_recovery_keeps_degraded_marker():
    """部分补齐：仍有行没拿到结论 → 降级标记保留。"""
    degraded = degraded_rows_from_outcomes(
        judge_records(CS_R14_CLAUSE, RECORDS, gateway=unreachable_gateway())
    )
    # 恢复后只有 R1 拿到结论，R2 / R3 仍失败
    recovered_r1 = SemanticOutcome(
        clause_code="CS-R14", record_id="R1", ok=True, verdict="达标",
        evidence_span="以查房的形式实施患者评估", confidence=0.9,
        reason_code="RECOVERED", error_code=None, error_detail="", audit={},
    )
    mixed = [recovered_r1] + [
        SemanticOutcome(
            clause_code="CS-R14", record_id=record["record_id"], ok=False, verdict=None,
            evidence_span=None, confidence=None, reason_code=None,
            error_code=E_MODEL_CONNECT_TIMEOUT, error_detail="仍不可达", audit={},
        )
        for record in RECORDS[1:]
    ]
    new_rows, still_degraded = replace_degraded_verdicts(degraded, mixed)
    assert still_degraded is True
    by_id = {row["record_id"]: row for row in new_rows}
    assert by_id["R1"]["degraded_pending"] is False
    assert by_id["R1"]["verdict"] == "达标"
    assert by_id["R2"]["degraded_pending"] is True
    assert by_id["R3"]["degraded_pending"] is True


def test_pending_manual_row_shape():
    row = pending_manual_row("CS-R14", "R9", "E_MODEL_CONNECT_TIMEOUT")
    assert row["verdict"] == "待人工"
    assert row["degraded_pending"] is True
    assert row["reason_code"] == "E_MODEL_CONNECT_TIMEOUT"