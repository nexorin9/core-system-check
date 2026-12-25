# -*- coding: utf-8 -*-
"""任务 11 验收测试：幂等写回质控台账（Idempotency-Key + 失败语义 + pending_writeback）。

验收口径（task.json id 11 · proof）：

1. 首次写回成功——出站请求形态逐项断言（URL / Authorization /
   Idempotency-Key / body 字段与 spec §2④ 一致）；
2. 重放同一幂等键：台账侧仍只有一份，二次返回首次结果（409 幂等命中）；
3. 422 不重试（请求计数 = 1）且进错误清单附不合规字段；
4. 5xx 注入时退避 2 次后置 pending_writeback 且结论未丢（判定行读回一致）；
5. 审计表无 UPDATE 路径（仓储接口扫描 + 触发器仍生效）。

**未实连范围（如实记录）**：本环境无质控台账实例，出站协议形态以
httpx ``MockTransport`` 协议替身在测试数据层验证（替身不是最终集成面）；
生产对接需 ``QC_BASE_URL`` / ``QC_API_TOKEN`` 环境变量。
"""

from __future__ import annotations

import json
import pathlib
import re
import sqlite3
from datetime import date

import httpx
import pytest

from core_system_check.engine.verdicts import (
    VERDICT_FAIL,
    VERDICT_PASS,
    EvidenceRef,
    VerdictRow,
)
from core_system_check.store import (
    STATE_PENDING_CONFIRM,
    STATE_PENDING_JUDGE,
    STATE_SUBMITTED,
    BatchRepository,
    VerdictRepository,
    open_db,
    verdict_snapshot_hash,
)
from core_system_check.workflow import (
    ACTION_JUDGE_DONE,
    ACTION_SUBMIT,
    EVENT_STATE_TRANSITION,
    EVENT_WRITEBACK,
    EVENT_WRITEBACK_FAILED,
    EVENT_WRITEBACK_RETRY,
    QC_BATCHES_PATH,
    AuditChain,
    BatchStateMachine,
    E_WRITEBACK_DEGRADED_BLOCKED,
    E_WRITEBACK_EXHAUSTED,
    E_WRITEBACK_HTTP_422,
    E_WRITEBACK_HTTP_5XX,
    E_WRITEBACK_NOT_CONFIGURED,
    E_WRITEBACK_TIMEOUT,
    E_WRITEBACK_UNCONFIRMED,
    E_STATE_TRANSITION_REJECTED,
    QcLedgerClient,
    WorkflowError,
    confirm_row,
    pending_writeback_count,
    replay_pending,
    writeback_batch,
    writeback_idempotency_key,
    withdraw_row,
)

#: 测试用凭据（非真实令牌；出站形态断言用）。
TOKEN = "test-token-not-real"
BASE_URL = "https://qc.stub.internal"


# ---------------------------------------------------------------------------
# 质控台账协议替身（仅测试数据层）
# ---------------------------------------------------------------------------


class LedgerStub:
    """质控台账协议替身：记录全部出站请求、按幂等键回放首次结果、注入失败形态。

    * ``mode="ok"``：首次 201 落 ``store``（台账侧「一份」），同键再现返回 409 + 首次结果；
    * ``mode="http_500" / "timeout" / "timeout_leak" / "http_422" / "http_401"``：
      对应失败形态（``timeout_leak`` 的异常文本里带令牌明文，核对脱敏）。
    """

    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.requests: list[dict] = []
        self.store: dict[str, dict] = {}
        self.first_result = {"accepted": True, "task_refs": ["<EXAMPLE_TASK_REF>"]}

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
        if self.mode == "http_500":
            return httpx.Response(500, json={"detail": "台账内部错误"})
        if self.mode == "timeout":
            raise httpx.ReadTimeout("注入的读超时", request=request)
        if self.mode == "timeout_leak":
            raise httpx.ReadTimeout(
                f"连接 {BASE_URL} 超时，携带凭据 {TOKEN} 的请求被中断", request=request
            )
        if self.mode == "http_422":
            return httpx.Response(
                422,
                json={
                    "invalid_fields": ["rule_hits[0].threshold", "evidence[2].line_no"],
                    "detail": "字段不合规",
                },
            )
        if self.mode == "http_401":
            return httpx.Response(401, json={"detail": "令牌失效"})
        if key in self.store:
            # 幂等命中：台账侧不产生第二份，回放首次结果（409）。
            return httpx.Response(409, json=self.store[key])
        self.store[key] = self.first_result
        return httpx.Response(201, json=self.first_result)

    @property
    def ledger_records(self) -> int:
        """台账侧记录数（按幂等键去重）。"""
        return len(self.store)

    @property
    def request_count(self) -> int:
        return len(self.requests)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def conn(tmp_path):
    connection = open_db(tmp_path / "writeback.db")
    yield connection
    connection.close()


def make_row(clause_code, verdict, staff_id):
    return VerdictRow(
        clause_code=clause_code,
        basis_doc="医疗质量安全核心制度要点",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        basis_text="工作日查房至少 2 次。",
        ward_code="WARD01",
        staff_id=staff_id,
        staff_name="合成",
        day=date(2026, 3, 4),
        is_workday=True,
        verdict=verdict,
        reason_code="" if verdict == VERDICT_PASS else "E_BELOW_THRESHOLD",
        observed_count=2 if verdict == VERDICT_PASS else 0,
        threshold=2,
        fixability="auto" if verdict == VERDICT_PASS else "manual",
        rule_set_version="v1",
        source_file="tests/samples/round_export.csv",
        evidence=(
            EvidenceRef("tests/samples/round_export.csv", 3, "查房记录原文", "RD20260304001"),
        ),
        operator_params={"观察次数": "2", "阈值": "2"},
        decision_path=("解析", "实体绑定", "规则"),
        subject_id="RD20260304001",
        subject_type="record",
    )


def two_rows():
    return [make_row("CS-R01", VERDICT_PASS, "S1"), make_row("CS-R02", VERDICT_FAIL, "S2")]


def make_confirmed_batch(conn, rows=None, confirmed_by="张主任"):
    """一个「待科室确认」批次：判定行已落库且全部确认。返回 (批次, 判定行)。"""
    rows = rows if rows is not None else two_rows()
    record = BatchRepository(conn).get_or_create(
        "WARD01", "2026-03", "v1", state=STATE_PENDING_JUDGE
    )
    VerdictRepository(conn).replace_for_batch(record.batch_ref, rows)
    machine = BatchStateMachine(conn)
    machine.advance(record.batch_ref, ACTION_JUDGE_DONE)
    for row in rows:
        confirm_row(conn, record.batch_ref, row, confirmed_by)
    return BatchRepository(conn).get(record.batch_ref), rows


def make_client(stub: LedgerStub) -> QcLedgerClient:
    return QcLedgerClient(base_url=BASE_URL, token=TOKEN, transport=stub.transport())


def draft_provider_stub(rows):
    """整改草稿提供者桩（生产实现来自 reporting/drafts.py，注入消费）。"""
    return [
        {"clause_code": row.clause_code, "draft": f"整改草稿：{row.clause_code}", "task_kind": "rectify"}
        for row in rows
        if row.verdict == VERDICT_FAIL
    ]


# ---------------------------------------------------------------------------
# ① 首次写回成功：出站请求形态逐项断言 + 状态推进 + 审计
# ---------------------------------------------------------------------------


def test_first_writeback_success_request_shape(conn):
    batch, rows = make_confirmed_batch(conn)
    stub = LedgerStub()
    client = make_client(stub)

    outcome = writeback_batch(conn, batch.batch_ref, client=client, draft_provider=draft_provider_stub)

    assert outcome.ok is True
    assert outcome.duplicate is False
    assert outcome.attempts == 1
    assert outcome.ledger_result == stub.first_result

    # 出站请求形态逐项断言（URL / 方法 / 头 / body 字段与 spec §2④ 一致）。
    assert stub.request_count == 1
    request = stub.requests[0]
    assert request["method"] == "POST"
    assert request["url"] == f"{BASE_URL}{QC_BATCHES_PATH}"
    assert request["headers"]["authorization"] == f"Bearer {TOKEN}"
    idempotency_key = request["headers"]["idempotency-key"]
    # 幂等键 = sha256(病区|期间|规则集版本) = batch_ref（同值同形）。
    assert idempotency_key == batch.batch_ref
    assert idempotency_key == writeback_idempotency_key("WARD01", "2026-03", "v1")

    body = request["body"]
    assert set(body.keys()) == {
        "batch_ref",
        "ward_code",
        "period",
        "rule_set_version",
        "rule_hits",
        "evidence",
        "rectification_drafts",
        "confirmed_by",
        "confirmed_at",
    }
    assert body["batch_ref"] == batch.batch_ref
    assert body["ward_code"] == "WARD01"
    assert body["period"] == "2026-03"
    assert body["rule_set_version"] == "v1"
    assert len(body["rule_hits"]) == len(rows)
    assert body["rule_hits"][0]["clause_code"] == "CS-R01"
    assert body["rule_hits"][0]["verdict"] == VERDICT_PASS
    assert len(body["evidence"]) == len(rows)  # 每行一条证据
    assert body["evidence"][0]["record_id"] == "RD20260304001"
    # 整改草稿来自注入的 draft_provider（不 import reporting/）。
    assert len(body["rectification_drafts"]) == 1
    assert body["rectification_drafts"][0]["clause_code"] == "CS-R02"
    # confirmed_by / confirmed_at 从确认记录组装。
    assert body["confirmed_by"] == "张主任"
    assert body["confirmed_at"]

    # 确认且写回成功 → 待科室确认 → 已提交。
    assert BatchRepository(conn).get(batch.batch_ref).state == STATE_SUBMITTED

    # 审计链：writeback + state_transition 各一条，可按时间序读出。
    chain = AuditChain(conn).chain(batch.batch_ref)
    types = [record.event_type for record in chain]
    assert types.count(EVENT_WRITEBACK) == 1
    transitions = [record for record in chain if record.event_type == EVENT_STATE_TRANSITION]
    assert any(record.payload["action"] == ACTION_SUBMIT for record in transitions)


# ---------------------------------------------------------------------------
# ② 幂等：重放同一幂等键，台账侧仍只有一份且二次返回首次结果
# ---------------------------------------------------------------------------


def test_duplicate_submission_idempotent_single_ledger_record(conn):
    batch, _rows = make_confirmed_batch(conn)
    stub = LedgerStub()
    client = make_client(stub)

    first = writeback_batch(conn, batch.batch_ref, client=client)
    assert first.ok and first.duplicate is False
    assert stub.ledger_records == 1

    # 已提交态的幂等重复提交：台账 409 回放首次结果，不产生第二份。
    second = writeback_batch(conn, batch.batch_ref, client=client)
    assert second.ok is True
    assert second.duplicate is True
    assert second.ledger_result == first.ledger_result
    assert stub.ledger_records == 1  # 台账侧记录数 = 1
    assert stub.request_count == 2  # 两次请求，一份记录

    # 状态不重复跃迁（已提交 → 已提交 非法，写回入口幂等处理）。
    record = BatchRepository(conn).get(batch.batch_ref)
    assert record.state == STATE_SUBMITTED
    transitions = [
        item
        for item in AuditChain(conn).chain(batch.batch_ref)
        if item.event_type == EVENT_STATE_TRANSITION and item.payload["action"] == ACTION_SUBMIT
    ]
    assert len(transitions) == 1


# ---------------------------------------------------------------------------
# ③ 422 字段不合规：不重试（请求计数 = 1）+ 进错误清单附不合规字段
# ---------------------------------------------------------------------------


def test_422_no_retry_and_error_list(conn):
    batch, _rows = make_confirmed_batch(conn)
    stub = LedgerStub(mode="http_422")
    client = make_client(stub)

    outcome = writeback_batch(conn, batch.batch_ref, client=client)
    assert outcome.ok is False
    assert outcome.error_code == E_WRITEBACK_HTTP_422
    assert outcome.invalid_fields == ("rule_hits[0].threshold", "evidence[2].line_no")
    assert outcome.pending is False  # 422 不占待写回队列
    assert stub.request_count == 1  # 不重试

    record = BatchRepository(conn).get(batch.batch_ref)
    assert record.state == STATE_PENDING_CONFIRM  # 状态不动
    assert record.pending_writeback is False

    # 错误清单落审计：附不合规字段。
    failed = [
        item
        for item in AuditChain(conn).chain(batch.batch_ref)
        if item.event_type == EVENT_WRITEBACK_FAILED
    ]
    assert len(failed) == 1
    assert failed[0].payload["invalid_fields"] == ["rule_hits[0].threshold", "evidence[2].line_no"]


# ---------------------------------------------------------------------------
# ④ 5xx / 超时：指数退避 ≤2 次 → pending_writeback，结论不丢
# ---------------------------------------------------------------------------


def test_5xx_backoff_twice_then_pending_writeback_conclusions_kept(conn):
    batch, rows = make_confirmed_batch(conn)
    stub = LedgerStub(mode="http_500")
    client = make_client(stub)
    delays: list[float] = []

    outcome = writeback_batch(
        conn, batch.batch_ref, client=client,
        backoff_base_ms=10, sleep=delays.append,
    )
    assert outcome.ok is False
    assert outcome.error_code == E_WRITEBACK_EXHAUSTED  # 退避超次归一
    assert outcome.pending is True
    assert outcome.attempts == 3  # 首次 + 退避 2 次
    assert stub.request_count == 3
    assert delays == [0.01, 0.02]  # 指数退避 schedule（秒；基数 10ms 可注入）
    assert outcome.backoff_schedule_ms == (10, 20)

    # pending_writeback 标记位置位（store batches 表），主状态保持「待科室确认」。
    record = BatchRepository(conn).get(batch.batch_ref)
    assert record.pending_writeback is True
    assert record.state == STATE_PENDING_CONFIRM
    assert pending_writeback_count(conn) == 1

    # 结论绝不丢：判定行仍在本地 SQLite，读回逐字段一致（快照哈希比对）。
    read_back = VerdictRepository(conn).list_for_batch(batch.batch_ref)
    assert len(read_back) == len(rows)
    assert sorted(verdict_snapshot_hash(row) for row in read_back) == sorted(
        verdict_snapshot_hash(row) for row in rows
    )

    # 审计链：writeback_retry ×2（含退避毫秒）+ writeback_failed ×1（底层 5xx）。
    chain = AuditChain(conn).chain(batch.batch_ref)
    retries = [item for item in chain if item.event_type == EVENT_WRITEBACK_RETRY]
    assert len(retries) == 2
    assert [item.payload["backoff_ms"] for item in retries] == [10, 20]
    failed = [item for item in chain if item.event_type == EVENT_WRITEBACK_FAILED]
    assert len(failed) == 1
    assert failed[0].payload["underlying_error_code"] == E_WRITEBACK_HTTP_5XX
    assert failed[0].payload["pending_writeback"] is True


def test_timeout_retryable_then_pending(conn):
    batch, _rows = make_confirmed_batch(conn)
    stub = LedgerStub(mode="timeout")
    client = make_client(stub)
    delays: list[float] = []

    outcome = writeback_batch(
        conn, batch.batch_ref, client=client,
        backoff_base_ms=5, sleep=delays.append,
    )
    assert outcome.ok is False
    assert outcome.error_code == E_WRITEBACK_EXHAUSTED
    assert outcome.pending is True
    assert stub.request_count == 3
    assert delays == [0.005, 0.01]
    chain = AuditChain(conn).chain(batch.batch_ref)
    retries = [item for item in chain if item.event_type == EVENT_WRITEBACK_RETRY]
    assert all(item.payload["error_code"] == E_WRITEBACK_TIMEOUT for item in retries)


def test_error_detail_never_echoes_token(conn):
    # 超时异常文本可能带令牌明文（timeout_leak 注入）→ 错误 detail 必须脱敏。
    batch, _rows = make_confirmed_batch(conn)
    stub = LedgerStub(mode="timeout_leak")
    client = make_client(stub)

    outcome = writeback_batch(
        conn, batch.batch_ref, client=client,
        backoff_base_ms=1, sleep=lambda _seconds: None,
    )
    assert outcome.ok is False
    assert TOKEN not in outcome.detail
    assert "***" in outcome.detail  # 脱敏占位


def test_401_not_retryable(conn):
    batch, _rows = make_confirmed_batch(conn)
    stub = LedgerStub(mode="http_401")
    client = make_client(stub)

    outcome = writeback_batch(conn, batch.batch_ref, client=client)
    assert outcome.ok is False
    assert outcome.error_code == "E_HTTP_401"  # 基础表错误码复用
    assert outcome.pending is False
    assert stub.request_count == 1  # 4xx 不重试


# ---------------------------------------------------------------------------
# ⑤ 失败队列重放 replay_pending
# ---------------------------------------------------------------------------


def test_replay_pending_clears_flag_and_submits(conn):
    batch, _rows = make_confirmed_batch(conn)
    stub = LedgerStub(mode="http_500")
    client = make_client(stub)

    failed = writeback_batch(
        conn, batch.batch_ref, client=client,
        backoff_base_ms=1, sleep=lambda _seconds: None,
    )
    assert failed.pending is True
    assert pending_writeback_count(conn) == 1

    # 台账恢复 → 重放。
    stub.mode = "ok"
    report = replay_pending(conn, client=client, draft_provider=draft_provider_stub,
                            backoff_base_ms=1, sleep=lambda _seconds: None)
    assert report.attempted == 1
    assert report.succeeded == 1
    assert report.still_pending == 0
    assert report.rejected == 0

    record = BatchRepository(conn).get(batch.batch_ref)
    assert record.pending_writeback is False  # 成功清标记
    assert record.state == STATE_SUBMITTED
    assert pending_writeback_count(conn) == 0

    # 重放成功落审计（writeback 事件带 replay 标记）+ 状态跃迁。
    chain = AuditChain(conn).chain(batch.batch_ref)
    writebacks = [item for item in chain if item.event_type == EVENT_WRITEBACK]
    assert len(writebacks) == 1
    assert writebacks[0].payload["replay"] is True

    # 无待写回批次时重放：空转。
    empty_report = replay_pending(conn, client=client)
    assert empty_report.attempted == 0


def test_replay_rejects_withdrawn_confirmation(conn):
    batch, rows = make_confirmed_batch(conn)
    stub = LedgerStub(mode="http_500")
    client = make_client(stub)
    writeback_batch(
        conn, batch.batch_ref, client=client,
        backoff_base_ms=1, sleep=lambda _seconds: None,
    )
    assert pending_writeback_count(conn) == 1

    # 重放前确认被撤回 → 闸拒发（403 语义），标记保留。
    withdraw_row(conn, batch.batch_ref, rows[0], actor="张主任")
    stub.mode = "ok"
    before = stub.request_count
    report = replay_pending(conn, client=client)
    assert report.rejected == 1
    assert report.succeeded == 0
    assert stub.request_count == before  # 拒发：不再发起请求
    record = BatchRepository(conn).get(batch.batch_ref)
    assert record.pending_writeback is True  # 标记保留，待重新确认后重放

    # 拒发本身落审计。
    failed = [
        item
        for item in AuditChain(conn).find(batch_ref=batch.batch_ref, event_type=EVENT_WRITEBACK_FAILED)
        if item.payload.get("replay") is True
    ]
    assert len(failed) == 1
    assert failed[0].payload["error_code"] == E_WRITEBACK_UNCONFIRMED


# ---------------------------------------------------------------------------
# ⑥ 前置拦截：降级批 / 状态闸 / 凭据位未配
# ---------------------------------------------------------------------------


def test_degraded_batch_blocks_writeback(conn):
    batch, _rows = make_confirmed_batch(conn)
    BatchStateMachine(conn).set_flags(batch.batch_ref, degraded=True)
    stub = LedgerStub()
    client = make_client(stub)

    with pytest.raises(WorkflowError) as excinfo:
        writeback_batch(conn, batch.batch_ref, client=client)
    assert excinfo.value.code == E_WRITEBACK_DEGRADED_BLOCKED
    assert stub.request_count == 0  # 降级批不触发写回（spec §9）


def test_writeback_requires_pending_confirm_state(conn):
    # 待判定态（未判定完成）不得写回。
    record = BatchRepository(conn).get_or_create(
        "WARD02", "2026-03", "v1", state=STATE_PENDING_JUDGE
    )
    VerdictRepository(conn).replace_for_batch(record.batch_ref, two_rows())
    stub = LedgerStub()
    client = make_client(stub)
    with pytest.raises(WorkflowError) as excinfo:
        writeback_batch(conn, record.batch_ref, client=client)
    assert excinfo.value.code == E_STATE_TRANSITION_REJECTED
    assert stub.request_count == 0


def test_unconfigured_credential_position_raises(conn, monkeypatch):
    monkeypatch.delenv("QC_BASE_URL", raising=False)
    monkeypatch.delenv("QC_API_TOKEN", raising=False)
    client = QcLedgerClient()  # 凭据位从环境变量读，缺失不抛——发请求时才拒
    with pytest.raises(WorkflowError) as excinfo:
        client.post(QC_BATCHES_PATH, {"batch_ref": "x"}, "key")
    assert excinfo.value.code == E_WRITEBACK_NOT_CONFIGURED
    assert "QC_BASE_URL" in excinfo.value.detail
    assert "QC_API_TOKEN" in excinfo.value.detail


# ---------------------------------------------------------------------------
# ⑦ 审计表无 UPDATE 路径（任务 11 步骤 4：仓储接口 + 触发器双核对）
# ---------------------------------------------------------------------------


def test_audit_table_has_no_update_path(conn):
    chain = AuditChain(conn)
    public_methods = {name for name in dir(chain) if not name.startswith("_")}
    forbidden = {
        "update", "delete", "remove", "modify", "truncate", "drop",
        "set", "upsert", "overwrite", "rewrite", "correct_in_place",
    }
    assert not (public_methods & forbidden), f"审计封装出现非只增接口：{public_methods & forbidden}"

    # 触发器仍生效：绕过封装直接写 SQL 也被拒绝。
    audit_id = chain.record("writeback", {"ok": True}, batch_ref="B1", actor="系统")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE audit SET actor = '篡改' WHERE audit_id = ?", (audit_id,))
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM audit WHERE audit_id = ?", (audit_id,))
    conn.rollback()

    # workflow 包源码层：不存在针对 audit 表的 UPDATE / DELETE SQL。
    workflow_dir = (
        pathlib.Path(__file__).resolve().parents[1]
        / "src" / "core_system_check" / "workflow"
    )
    for source in sorted(workflow_dir.glob("*.py")):
        text = source.read_text(encoding="utf-8")
        assert not re.search(r"(UPDATE|DELETE\s+FROM)\s+audit\b", text, re.IGNORECASE), source.name
