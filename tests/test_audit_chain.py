# -*- coding: utf-8 -*-
"""任务 45 验收测试：只增不改审计链（字段齐全 + 更正留痕 + 底稿导出）。

验收口径（task.json id 45 · proof）：

1. 审计行只增不改——尝试改写被拒：直接 SQL UPDATE 触发器拒绝 +
   仓储 / 封装接口无 UPDATE / DELETE 方法（代码分层 + 表级触发器双保险）；
2. 更正生成新行且原行仍在（``prev_audit_id`` 引用被更正行）；
3. 与状态机 / 确认闸 / 写回联动：确认、撤回、状态跃迁、写回成功 / 失败 /
   重放各落审计行，一条批次的全部动作可按时间序读出；
4. 审计字段齐全可导出为核查底稿（``to_export_rows``）：条款号 / 依据原文
   摘录 / 证据行 / 算子参数 / 规则集版本 / 模型调用元数据 / 确认人 /
   确认时间 / 前后状态 / 操作类型。
"""

from __future__ import annotations

import json
import pathlib
import re
import sqlite3
from datetime import date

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
    AuditRepository,
    BatchRepository,
    VerdictRepository,
    open_db,
    verdict_snapshot_hash,
)
from core_system_check.workflow import (
    ACTION_JUDGE_DONE,
    ACTION_SUBMIT,
    ALL_EVENT_TYPES,
    AUDIT_EXPORT_COLUMNS,
    EVENT_CONFIRM,
    EVENT_CORRECTION,
    EVENT_STATE_TRANSITION,
    EVENT_WRITEBACK,
    EVENT_WRITEBACK_FAILED,
    EVENT_WRITEBACK_RETRY,
    EVENT_WITHDRAW,
    AuditChain,
    BatchStateMachine,
    confirm_row,
    to_export_rows,
    verdict_payload,
    withdraw_row,
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def conn(tmp_path):
    connection = open_db(tmp_path / "audit.db")
    yield connection
    connection.close()


def make_row(verdict=VERDICT_PASS, staff_id="S1"):
    return VerdictRow(
        clause_code="CS-R01",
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
        fixability="auto",
        rule_set_version="v1-cal-2026-lvl-1",
        source_file="tests/samples/round_export.csv",
        evidence=(
            EvidenceRef("tests/samples/round_export.csv", 118, "2026-03-04 查房记录", "RD1"),
        ),
        operator_params={"观察次数": "2", "阈值": "2", "group": "WARD01/S1/2026-03-04"},
        decision_path=("解析", "实体绑定", "规则"),
        subject_id="RD1",
        subject_type="record",
    )


# ---------------------------------------------------------------------------
# ① 只增不改：接口层 + 源码层 + SQL 层三重核对
# ---------------------------------------------------------------------------


def test_audit_interfaces_expose_no_mutation_path():
    # AuditRepository 与 AuditChain 的公开接口都没有 UPDATE / DELETE 路径。
    forbidden = {
        "update", "delete", "remove", "modify", "truncate", "drop",
        "set", "upsert", "overwrite", "rewrite", "correct_in_place",
    }
    repo_methods = {name for name in dir(AuditRepository) if not name.startswith("_")}
    assert not (repo_methods & forbidden)
    assert {"append", "correct", "get", "list_for_batch", "list_all", "count"} <= repo_methods

    chain_methods = {name for name in dir(AuditChain) if not name.startswith("_")}
    assert not (chain_methods & forbidden)


def test_workflow_sources_have_no_audit_mutation_sql():
    # 源码层：workflow 包不存在针对 audit 表的 UPDATE / DELETE SQL。
    workflow_dir = (
        pathlib.Path(__file__).resolve().parents[1]
        / "src" / "core_system_check" / "workflow"
    )
    sources = sorted(workflow_dir.glob("*.py"))
    assert sources, "workflow 包源码不可见"
    for source in sources:
        text = source.read_text(encoding="utf-8")
        assert not re.search(r"(UPDATE|DELETE\s+FROM)\s+audit\b", text, re.IGNORECASE), source.name


def test_trigger_rejects_direct_sql_update_and_delete(conn):
    chain = AuditChain(conn)
    first_id = chain.record(
        EVENT_STATE_TRANSITION,
        {"from_state": STATE_PENDING_JUDGE, "to_state": STATE_PENDING_CONFIRM, "action": ACTION_JUDGE_DONE},
        batch_ref="B1",
        actor="判定内核",
    )
    conn.commit()

    # 触发器兜底：绕过封装直接写 SQL 也被数据库拒绝。
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE audit SET event_type = '篡改' WHERE audit_id = ?", (first_id,))
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM audit WHERE audit_id = ?", (first_id,))
    conn.rollback()

    # 原行仍在（拒绝改写 ≠ 删除）。
    assert chain.get(first_id) is not None
    assert chain.get(first_id).event_type == EVENT_STATE_TRANSITION


# ---------------------------------------------------------------------------
# ② 更正留痕：新行引用原行 audit_id，原行不可变
# ---------------------------------------------------------------------------


def test_correction_appends_new_row_referencing_original(conn):
    chain = AuditChain(conn)
    original_id = chain.record(
        EVENT_STATE_TRANSITION,
        {"from_state": STATE_PENDING_JUDGE, "to_state": STATE_PENDING_CONFIRM, "action": ACTION_JUDGE_DONE},
        batch_ref="B1",
        actor="系统",
    )
    conn.commit()
    original = chain.get(original_id)

    corrected_id = chain.correct(
        original_id,
        EVENT_STATE_TRANSITION,
        {"from_state": STATE_PENDING_JUDGE, "to_state": STATE_PENDING_JUDGE, "note": "误操作更正"},
        actor="张主任",
    )
    conn.commit()

    # 原行不可变。
    after = chain.get(original_id)
    assert after.payload == original.payload
    assert after.event_type == original.event_type
    assert after.actor == original.actor

    # 更正 = 新行，prev_audit_id 引用被更正行；操作类型仍可在审计链读出。
    correction = chain.get(corrected_id)
    assert correction is not None
    assert correction.prev_audit_id == original_id
    assert correction.actor == "张主任"
    assert chain.count() == 2
    # 更正行本身也是审计行（只增）：再次更正引用更正行，原行永远在。
    twice_id = chain.correct(corrected_id, EVENT_STATE_TRANSITION, {"note": "二次更正"}, actor="张主任")
    conn.commit()
    assert chain.get(twice_id).prev_audit_id == corrected_id
    assert chain.get(original_id) is not None


# ---------------------------------------------------------------------------
# ③ 与状态机 / 确认闸 / 写回联动：全部动作按时间序可读
# ---------------------------------------------------------------------------


def test_full_batch_chain_is_time_ordered_and_complete(conn):
    record = BatchRepository(conn).get_or_create(
        "WARD01", "2026-03", "v1", state=STATE_PENDING_JUDGE
    )
    row = make_row()
    VerdictRepository(conn).replace_for_batch(record.batch_ref, [row])
    machine = BatchStateMachine(conn)

    # 判定完成（状态跃迁）。
    machine.advance(record.batch_ref, ACTION_JUDGE_DONE, actor="判定内核")
    # 确认。
    confirm_row(conn, record.batch_ref, row, "张主任")
    # 逐条撤回。
    withdraw_row(conn, record.batch_ref, row, actor="张主任")
    # 再确认 + 写回成功（状态跃迁 待科室确认→已提交）。
    confirm_row(conn, record.batch_ref, row, "张主任")
    machine.advance(record.batch_ref, ACTION_SUBMIT, actor="写回")
    # 写回失败形态（重试 + 终态失败）手工落审计（真实路径在 test_writeback 核对）。
    chain = AuditChain(conn)
    chain.record(EVENT_WRITEBACK_RETRY, {"attempt": 1, "backoff_ms": 50}, batch_ref=record.batch_ref, actor="写回")
    chain.record(EVENT_WRITEBACK_FAILED, {"ok": False, "error_code": "E_HTTP_5XX"}, batch_ref=record.batch_ref, actor="写回")
    conn.commit()

    rows = chain.chain(record.batch_ref)
    # 全部动作可按时间序（audit_id 递增）读出。
    ids = [item.audit_id for item in rows]
    assert ids == sorted(ids)
    types = [item.event_type for item in rows]
    assert types.count(EVENT_STATE_TRANSITION) == 2  # judge_done + submit
    assert types.count(EVENT_CONFIRM) == 2
    assert types.count(EVENT_WITHDRAW) == 1
    assert types.count(EVENT_WRITEBACK_RETRY) == 1
    assert types.count(EVENT_WRITEBACK_FAILED) == 1
    # 确认 / 撤回审计行带判定快照与确认人（字段齐全）。
    confirm_rows = [item for item in rows if item.event_type == EVENT_CONFIRM]
    assert all(item.payload["snapshot_hash"] == verdict_snapshot_hash(row) for item in confirm_rows)
    assert all(item.actor == "张主任" for item in confirm_rows)


# ---------------------------------------------------------------------------
# ④ 审计字段齐全可导出为核查底稿
# ---------------------------------------------------------------------------


def test_verdict_payload_covers_all_audit_fields():
    row = make_row(verdict=VERDICT_FAIL)
    model_metadata = {
        "model": "qwen2.5-32b",
        "base_url_host": "model.internal",
        "prompt_hash": "ab" * 32,
        "schema_hash": "cd" * 32,
        "latency_ms": 123.4,
        "retry_count": 0,
        "result_status": "ok",
        "input_digest": "ef" * 32,
    }
    payload = verdict_payload(
        row,
        model_metadata=model_metadata,
        confirmed_by="张主任",
        confirmed_at="2026-03-31T10:00:00Z",
        from_state=STATE_PENDING_CONFIRM,
        to_state=STATE_PENDING_CONFIRM,
    )
    # spec §5「安全审计」点名字段逐项在。
    for key in (
        "clause_code",          # 条款号
        "basis_text",           # 依据原文摘录
        "evidence",             # 证据行
        "operator_params",      # 算子参数
        "rule_set_version",     # 规则集版本
        "model_metadata",       # 模型调用元数据
        "confirmed_by",         # 确认人
        "confirmed_at",         # 确认时间
        "from_state",           # 前后状态
        "to_state",
        "decision_path",
        "denominator_note",
        "subject_id",
        "subject_type",
    ):
        assert key in payload, key
    assert payload["model_metadata"] == model_metadata
    # 缺省注入：模型调用元数据默认空（workflow 不 import semantics/）。
    default_payload = verdict_payload(row)
    assert default_payload["model_metadata"] == {}


def test_to_export_rows_columns_complete_and_parseable(conn):
    record = BatchRepository(conn).get_or_create(
        "WARD01", "2026-03", "v1", state=STATE_PENDING_JUDGE
    )
    chain = AuditChain(conn)
    row = make_row()
    audit_id = chain.record(
        EVENT_CONFIRM,
        verdict_payload(
            row,
            confirmed_by="张主任",
            confirmed_at="2026-03-31T10:00:00Z",
            from_state=STATE_PENDING_CONFIRM,
            to_state=STATE_PENDING_CONFIRM,
            extra={"custom_note": "底稿附加说明"},
        ),
        batch_ref=record.batch_ref,
        actor="张主任",
    )
    conn.commit()

    exported = to_export_rows(chain.chain(record.batch_ref))
    assert len(exported) == 1
    exported_row = exported[0]
    # 列契约：AUDIT_EXPORT_COLUMNS 全列齐备。
    assert set(exported_row.keys()) == set(AUDIT_EXPORT_COLUMNS)
    assert exported_row["audit_id"] == str(audit_id)
    assert exported_row["event_type"] == EVENT_CONFIRM
    assert exported_row["clause_code"] == "CS-R01"
    assert exported_row["basis_text"] == "工作日查房至少 2 次。"
    assert exported_row["confirmed_by"] == "张主任"
    assert exported_row["confirmed_at"] == "2026-03-31T10:00:00Z"
    assert exported_row["from_state"] == STATE_PENDING_CONFIRM
    # JSON 列可解析回结构。
    assert json.loads(exported_row["operator_params"])["阈值"] == "2"
    assert json.loads(exported_row["model_metadata"]) == {}
    assert json.loads(exported_row["decision_path"]) == ["解析", "实体绑定", "规则"]
    # 非常规键收进 detail，底稿行不丢信息。
    assert json.loads(exported_row["detail"])["custom_note"] == "底稿附加说明"


def test_event_types_are_a_closed_set(tmp_path):
    # 操作类型集合是闭集：未登记类型不得静默入账。
    assert EVENT_CORRECTION in ALL_EVENT_TYPES
    connection = open_db(tmp_path / "closed.db")
    try:
        chain = AuditChain(connection)
        with pytest.raises(ValueError):
            chain.record("not_a_registered_event", {}, batch_ref="B1")
        # 已登记类型可正常入账。
        audit_id = chain.record(EVENT_WRITEBACK, {"ok": True}, batch_ref="B1", actor="系统")
        connection.commit()
        assert chain.get(audit_id).event_type == EVENT_WRITEBACK
    finally:
        connection.close()
