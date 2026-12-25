# -*- coding: utf-8 -*-
"""任务 46 验收测试：整改回流闭环 + 季度条款级汇总写回（口径不可比即拒发）。

验收口径（task.json id 46 · proof）：

1. 整改回流推进状态并记录闭环计数：已提交→整改中→已闭环（状态机驱动 +
   审计留痕）；闭环计数回指任务单（task_ref）；
2. 重复回流幂等：同一 task_ref 回流两次只计一次；
3. 版本不一致时汇总被拒（E_ROLLUP_INCOMPARABLE）且台账无新增记录
   （请求计数 = 0，排行不产出）；
4. 汇总写回走确认闸语义（缺确认 403 拒发；载荷变化旧确认失效）；
5. 回流与汇总各落审计行。

汇总统计由并行代理的 engine/statistics.py 产出——本测试以 ``payload_provider``
桩注入（workflow 不 import engine.statistics）；台账出站以 MockTransport
协议替身验证（未实连范围如实记录，生产对接需 QC_BASE_URL / QC_API_TOKEN）。
"""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest

from core_system_check.engine.verdicts import VERDICT_PASS, EvidenceRef, VerdictRow
from core_system_check.store import (
    STATE_CLOSED,
    STATE_PENDING_JUDGE,
    STATE_RECTIFYING,
    BatchRepository,
    ConfirmationRepository,
    VerdictRepository,
    archive_month,
    open_db,
)
from core_system_check.workflow import (
    ACTION_JUDGE_DONE,
    ACTION_SUBMIT,
    EVENT_CLOSE_FLOWBACK,
    EVENT_CONFIRM,
    EVENT_RECTIFY_FLOWBACK,
    EVENT_ROLLUP,
    EVENT_ROLLUP_REJECTED,
    EVENT_STATE_TRANSITION,
    QC_ROLLUPS_PATH,
    AuditChain,
    BatchStateMachine,
    E_CONFIRM_SNAPSHOT_STALE,
    E_ROLLUP_INCOMPARABLE,
    E_STATE_TRANSITION_REJECTED,
    E_WRITEBACK_UNCONFIRMED,
    QcLedgerClient,
    WorkflowError,
    closure_count,
    closed_task_refs,
    close_flowback,
    confirm_rollup,
    participating_versions,
    rectify_flowback,
    rollup_idempotency_key,
    writeback_rollup,
)

TOKEN = "test-token-not-real"
BASE_URL = "https://qc.stub.internal"


# ---------------------------------------------------------------------------
# 台账替身与载荷提供者桩
# ---------------------------------------------------------------------------


class RollupLedgerStub:
    """汇总接口协议替身：记录请求、按幂等键回放首次结果（409）。"""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.store: dict[str, dict] = {}

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(
            {
                "method": request.method,
                "url": str(request.url),
                "headers": {key.lower(): value for key, value in request.headers.items()},
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        key = request.headers.get("Idempotency-Key")
        if key in self.store:
            return httpx.Response(409, json=self.store[key])
        self.store[key] = {"accepted": True, "rollup_ref": "<EXAMPLE_ROLLUP_REF>"}
        return httpx.Response(201, json=self.store[key])

    @property
    def request_count(self) -> int:
        return len(self.requests)


def rollup_payload_stub(clause_rank_count=3):
    """汇总载荷提供者桩（生产实现来自 engine/statistics.py，注入消费）。"""

    def provider(period: str, rule_set_version: str) -> dict:
        return {
            "clause_rank": [
                {"clause_code": f"CS-R{i:02d}", "rate": 1.0 - i * 0.1, "decided": 10}
                for i in range(1, clause_rank_count + 1)
            ],
            "consecutive_breach": [
                {"ward_code": "WARD02", "clause_code": "CS-R03", "months": 2}
            ],
            "uncovered_clauses": ["CS-R17", "CS-R18", "CS-R19"],
            "period": period,
            "rule_set_version": rule_set_version,
        }

    return provider


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def conn(tmp_path):
    connection = open_db(tmp_path / "rollup.db")
    yield connection
    connection.close()


def submitted_batch(conn, ward="WARD01", period="2026-03", version="v1"):
    """一个推进到「已提交」的批次（带判定行；回流入口只认状态）。"""
    record = BatchRepository(conn).get_or_create(
        ward, period, version, state=STATE_PENDING_JUDGE
    )
    row = VerdictRow(
        clause_code="CS-R01",
        basis_doc="医疗质量安全核心制度要点",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        basis_text="工作日查房至少 2 次。",
        ward_code=ward,
        staff_id="S1",
        staff_name="合成",
        day=date(2026, 3, 4),
        is_workday=True,
        verdict=VERDICT_PASS,
        reason_code="",
        observed_count=2,
        threshold=2,
        fixability="auto",
        rule_set_version=version,
        source_file="tests/samples/round_export.csv",
        evidence=(EvidenceRef("tests/samples/round_export.csv", 3, "查房记录", "RD1"),),
        operator_params={},
        decision_path=("解析", "实体绑定", "规则"),
    )
    VerdictRepository(conn).replace_for_batch(record.batch_ref, [row])
    machine = BatchStateMachine(conn)
    machine.advance(record.batch_ref, ACTION_JUDGE_DONE)
    machine.advance(record.batch_ref, ACTION_SUBMIT)
    return BatchRepository(conn).get(record.batch_ref)


# ---------------------------------------------------------------------------
# ① 整改回流推进状态 + 闭环计数回指任务单
# ---------------------------------------------------------------------------


def test_rectify_and_close_flowback_advances_state_and_counts(conn):
    batch = submitted_batch(conn)
    machine = BatchStateMachine(conn)

    result = rectify_flowback(conn, batch.batch_ref, "RT-EXAMPLE-001")
    assert result.ok is True
    assert result.duplicate is False
    assert result.state == STATE_RECTIFYING
    assert machine.current_state(batch.batch_ref) == STATE_RECTIFYING

    result = close_flowback(conn, batch.batch_ref, "RT-EXAMPLE-001")
    assert result.ok is True
    assert result.state == STATE_CLOSED
    assert machine.current_state(batch.batch_ref) == STATE_CLOSED

    # 闭环计数落审计（可回指任务单）。
    assert closure_count(conn, "2026-03", "v1") == 1
    assert closed_task_refs(conn, "2026-03", "v1") == ("RT-EXAMPLE-001",)

    # 回流与状态跃迁各落审计行。
    chain = AuditChain(conn).chain(batch.batch_ref)
    types = [item.event_type for item in chain]
    assert types.count(EVENT_RECTIFY_FLOWBACK) == 1
    assert types.count(EVENT_CLOSE_FLOWBACK) == 1
    # judge_done / submit / rectify_flowback / close_flowback 四次状态跃迁各落审计。
    assert types.count(EVENT_STATE_TRANSITION) == 4
    rectify_rows = [item for item in chain if item.event_type == EVENT_RECTIFY_FLOWBACK]
    close_rows = [item for item in chain if item.event_type == EVENT_CLOSE_FLOWBACK]
    assert rectify_rows[0].payload["task_ref"] == "RT-EXAMPLE-001"
    assert close_rows[0].payload["task_ref"] == "RT-EXAMPLE-001"
    assert close_rows[0].payload["to_state"] == STATE_CLOSED


def test_closure_count_survives_archive(conn):
    batch = submitted_batch(conn)
    rectify_flowback(conn, batch.batch_ref, "RT-EXAMPLE-002")
    close_flowback(conn, batch.batch_ref, "RT-EXAMPLE-002")
    assert closure_count(conn, "2026-03", "v1") == 1

    # 批次归档后：闭环计数仍可查（审计行不随归档消失，回指走归档表）。
    archive_month(conn, "2026-03")
    assert BatchRepository(conn).get(batch.batch_ref) is None  # 主表已无
    assert closure_count(conn, "2026-03", "v1") == 1
    assert closed_task_refs(conn, "2026-03", "v1") == ("RT-EXAMPLE-002",)
    # 期间过滤不串月。
    assert closure_count(conn, "2026-04", "v1") == 0


# ---------------------------------------------------------------------------
# ② 重复回流幂等：同一 task_ref 只计一次
# ---------------------------------------------------------------------------


def test_duplicate_flowback_is_idempotent(conn):
    batch = submitted_batch(conn)
    machine = BatchStateMachine(conn)

    first = rectify_flowback(conn, batch.batch_ref, "RT-EXAMPLE-003")
    assert first.duplicate is False
    second = rectify_flowback(conn, batch.batch_ref, "RT-EXAMPLE-003")
    assert second.duplicate is True
    assert second.state == STATE_RECTIFYING
    # 幂等跳过：不产生第二条回流审计。
    chain = AuditChain(conn).chain(batch.batch_ref)
    assert len([item for item in chain if item.event_type == EVENT_RECTIFY_FLOWBACK]) == 1

    close_flowback(conn, batch.batch_ref, "RT-EXAMPLE-003")
    dup_close = close_flowback(conn, batch.batch_ref, "RT-EXAMPLE-003")
    assert dup_close.duplicate is True
    assert closure_count(conn, "2026-03", "v1") == 1  # 只计一次
    assert len(
        [item for item in AuditChain(conn).chain(batch.batch_ref) if item.event_type == EVENT_CLOSE_FLOWBACK]
    ) == 1

    # 已闭环是终态：不同任务单再回流 → 非法（不默默接受）。
    with pytest.raises(WorkflowError) as excinfo:
        close_flowback(conn, batch.batch_ref, "RT-EXAMPLE-004")
    assert excinfo.value.code == E_STATE_TRANSITION_REJECTED


def test_flowback_requires_valid_state(conn):
    # 待判定态不得整改回流。
    record = BatchRepository(conn).get_or_create(
        "WARD03", "2026-03", "v1", state=STATE_PENDING_JUDGE
    )
    with pytest.raises(WorkflowError) as excinfo:
        rectify_flowback(conn, record.batch_ref, "RT-X")
    assert excinfo.value.code == E_STATE_TRANSITION_REJECTED
    # task_ref 为空 → 拒（回流必须回指任务单）。
    batch = submitted_batch(conn, ward="WARD04")
    with pytest.raises(ValueError):
        rectify_flowback(conn, batch.batch_ref, "  ")


# ---------------------------------------------------------------------------
# ③ 口径不可比拒发：版本不一致 → 请求计数 = 0、排行不产出
# ---------------------------------------------------------------------------


def test_incomparable_versions_rejected_without_request(conn):
    submitted_batch(conn, ward="WARD01", version="v1")
    submitted_batch(conn, ward="WARD02", version="v2")  # 同期间混入不同口径

    provider = rollup_payload_stub()
    provider_calls: list[tuple] = []

    def counting_provider(period, version):
        provider_calls.append((period, version))
        return provider(period, version)

    stub = RollupLedgerStub()
    client = QcLedgerClient(base_url=BASE_URL, token=TOKEN, transport=stub.transport())

    with pytest.raises(WorkflowError) as excinfo:
        writeback_rollup(
            conn, "2026-03", "v1", payload_provider=counting_provider, client=client
        )
    assert excinfo.value.code == E_ROLLUP_INCOMPARABLE
    assert "v2" in excinfo.value.detail
    # 不产出排行（provider 不被调用）、台账无新增记录（请求计数 = 0）。
    assert provider_calls == []
    assert stub.request_count == 0

    # 整批标「口径不可比」→ 审计行留痕。
    rejected = AuditChain(conn).find(event_type=EVENT_ROLLUP_REJECTED)
    assert len(rejected) == 1
    assert rejected[0].payload["mismatched_versions"] == ["v2"]
    assert rejected[0].payload["period"] == "2026-03"


def test_participating_versions_spans_archive(conn):
    submitted_batch(conn, ward="WARD01", version="v1")
    assert participating_versions(conn, "2026-03") == ("v1",)
    # 归档表里的批次同样参与口径核对。
    submitted_batch(conn, ward="WARD05", period="2026-02", version="v9")
    archive_month(conn, "2026-02")
    assert participating_versions(conn, "2026-02") == ("v9",)


# ---------------------------------------------------------------------------
# ④ 汇总写回：确认闸（403 语义复用）+ 出站形态 + 幂等 + 快照失效
# ---------------------------------------------------------------------------


def test_rollup_requires_confirmation_then_writes_back(conn):
    submitted_batch(conn, ward="WARD01", version="v1")
    submitted_batch(conn, ward="WARD02", version="v1")  # 同口径，可比

    provider = rollup_payload_stub()
    payload = provider("2026-03", "v1")
    stub = RollupLedgerStub()
    client = QcLedgerClient(base_url=BASE_URL, token=TOKEN, transport=stub.transport())

    # 缺确认 → 403 语义拒发（请求计数 = 0）。
    with pytest.raises(WorkflowError) as excinfo:
        writeback_rollup(conn, "2026-03", "v1", payload_provider=provider, client=client)
    assert excinfo.value.code == E_WRITEBACK_UNCONFIRMED
    assert "尚未确认" in excinfo.value.detail
    assert stub.request_count == 0

    # 院级质控数据岗确认汇总载荷 → 允许写回。
    confirm_rollup(conn, "2026-03", "v1", payload, "质控科数据岗")
    outcome = writeback_rollup(conn, "2026-03", "v1", payload_provider=provider, client=client)
    assert outcome.ok is True
    assert outcome.duplicate is False

    # 出站形态：URL / 幂等键 / body 字段。
    request = stub.requests[0]
    assert request["method"] == "POST"
    assert request["url"] == f"{BASE_URL}{QC_ROLLUPS_PATH}"
    assert request["headers"]["authorization"] == f"Bearer {TOKEN}"
    assert request["headers"]["idempotency-key"] == rollup_idempotency_key("2026-03", "v1")
    assert set(request["body"].keys()) == {
        "period",
        "rule_set_version",
        "clause_rank",
        "consecutive_breach",
        "uncovered_clauses",
    }
    assert len(request["body"]["clause_rank"]) == 3
    assert request["body"]["uncovered_clauses"] == ["CS-R17", "CS-R18", "CS-R19"]

    # 汇总落审计（batch_ref = 汇总幂等键，与批次审计区分）。
    rollup_audits = AuditChain(conn).find(batch_ref=rollup_idempotency_key("2026-03", "v1"))
    assert len([item for item in rollup_audits if item.event_type == EVENT_ROLLUP]) == 1
    assert len([item for item in rollup_audits if item.event_type == EVENT_CONFIRM]) == 1

    # 幂等：同载荷重发 → 409 回放首次结果，台账仍一份。
    again = writeback_rollup(conn, "2026-03", "v1", payload_provider=provider, client=client)
    assert again.ok is True
    assert again.duplicate is True
    assert again.ledger_result == outcome.ledger_result
    assert len(stub.store) == 1


def test_rollup_confirmation_stale_on_payload_change(conn):
    submitted_batch(conn, version="v1")
    provider = rollup_payload_stub()
    payload = provider("2026-03", "v1")
    stub = RollupLedgerStub()
    client = QcLedgerClient(base_url=BASE_URL, token=TOKEN, transport=stub.transport())

    confirm_rollup(conn, "2026-03", "v1", payload, "质控科数据岗")

    # 统计重算后载荷变化 → 旧确认失效，须重新确认。
    changed_payload = dict(payload, clause_rank=payload["clause_rank"][:2])
    changed_provider = lambda _period, _version: changed_payload  # noqa: E731
    with pytest.raises(WorkflowError) as excinfo:
        writeback_rollup(
            conn, "2026-03", "v1", payload_provider=changed_provider, client=client
        )
    assert excinfo.value.code == E_CONFIRM_SNAPSHOT_STALE
    assert stub.request_count == 0

    # 重新确认新载荷 → 放行。
    confirm_rollup(conn, "2026-03", "v1", changed_payload, "质控科数据岗")
    outcome = writeback_rollup(
        conn, "2026-03", "v1", payload_provider=changed_provider, client=client
    )
    assert outcome.ok is True
    assert stub.request_count == 1


def test_rollup_payload_missing_fields_rejected(conn):
    submitted_batch(conn, version="v1")
    stub = RollupLedgerStub()
    client = QcLedgerClient(base_url=BASE_URL, token=TOKEN, transport=stub.transport())

    def broken_provider(period, version):
        return {"clause_rank": []}  # 缺 consecutive_breach / uncovered_clauses

    with pytest.raises(WorkflowError) as excinfo:
        writeback_rollup(
            conn, "2026-03", "v1", payload_provider=broken_provider, client=client
        )
    assert excinfo.value.code == "E_FIELD_MISSING"  # 基础表错误码复用
    assert stub.request_count == 0


def test_rollup_confirmation_record_uses_sentinel_key(conn):
    # 汇总确认以哨兵自然键登记进 confirmations 表（与判定行确认区分）。
    confirm_rollup(conn, "2026-03", "v1", {"a": 1}, "质控科数据岗")
    record = ConfirmationRepository(conn).latest_natural(
        rollup_idempotency_key("2026-03", "v1"), "ROLLUP", "", "", None
    )
    assert record is not None
    assert record.confirmed_by == "质控科数据岗"
    assert record.day is None  # 汇总确认无「日」维度（忠实于存储值）
