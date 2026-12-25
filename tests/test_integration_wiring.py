# -*- coding: utf-8 -*-
"""集成接线测试（主代理）：draft_provider 与降级批导出标注的生产接线。

覆盖各波代理交接留下的两个集成缺口：

1. 写回 body 的 ``rectification_drafts`` 默认由 ``reporting/drafts.generate_drafts``
   供给（workflow-agent 交接：「draft_provider 注入契约，生产接线归 cli/主代理」）；
2. 降级批「三处显式可见」之第三处（导出行）消费
   ``semantics/degrade.degraded_export_annotation``（ui-agent 交接偏差 #6：
   reporting/export.py 尚未消费，主代理集成接线）。

台账协议替身（LedgerStub / MockTransport）仅测试数据层；产品代码保留真实协议边界。
"""

from __future__ import annotations

import csv
import dataclasses
import io
import pathlib

import pytest

from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VerdictRow,
)
from core_system_check.reporting.export import (
    WORKBOOK_COLUMNS,
    WORKBOOK_COLUMNS_DEGRADED,
    write_workbook_csv,
    write_workbook_xlsx,
)
from core_system_check.semantics.degrade import build_degraded_batch_patch
from core_system_check.ui.workbench import Workbench, default_draft_provider

from test_writeback import LedgerStub, make_client, make_confirmed_batch, make_row


# ---------------------------------------------------------------------------
# ① draft_provider 生产接线
# ---------------------------------------------------------------------------


def test_default_draft_provider_shape():
    """适配层：generate_drafts 的 dataclass → 写回 body 要的 Mapping 列表。"""
    rows = [make_row("CS-R01", VERDICT_PASS, "S1"), make_row("CS-R02", VERDICT_FAIL, "S2")]
    drafts = default_draft_provider(rows)
    assert isinstance(drafts, list) and drafts
    for item in drafts:
        assert isinstance(item, dict)
        assert {
            "draft_id",
            "clause_code",
            "fixability",
            "bucket",
            "title",
            "body",
            "basis_no",
            "basis_clause",
            "status",
        } <= set(item)
        # 草稿一律停在「待人工判定」（责任边界：不自动定性、不替科室签结论）
        assert item["status"] == "待人工判定"
    assert any(item["clause_code"] == "CS-R02" for item in drafts)


def test_default_draft_provider_exempt_and_rejected():
    """豁免行走 exempt 档；拒判行（条款号空）不出稿。"""
    exempt_row = dataclasses.replace(
        make_row("CS-R10", VERDICT_EXEMPT, "S3"),
        operator_params={"豁免依据": "急诊手术，制度豁免"},
    )
    rejected_row = make_row("", VERDICT_FAIL, "S4")
    drafts = default_draft_provider([exempt_row, rejected_row])
    assert all(item["clause_code"] != "" for item in drafts), "拒判行不出稿"
    exempt_drafts = [item for item in drafts if item["clause_code"] == "CS-R10"]
    assert exempt_drafts and "豁免" in exempt_drafts[0]["bucket"]


def test_workbench_writeback_carries_rectification_drafts(tmp_path):
    """界面写回路径：body 的 rectification_drafts 由默认 draft_provider 供给。"""
    wb = Workbench(
        tmp_path / "integration.db",
        demotion_state_path=tmp_path / "demotion.json",
    )
    conn = wb.conn
    try:
        batch, _rows = make_confirmed_batch(conn)
        stub = LedgerStub()
        outcome = wb.writeback(batch.batch_ref, client=make_client(stub))
        assert outcome.ok is True
        assert stub.request_count == 1
        body = stub.requests[0]["body"]
        drafts = body["rectification_drafts"]
        assert drafts, "写回 body 的 rectification_drafts 不得为空（生产接线生效）"
        assert any(item["clause_code"] == "CS-R02" for item in drafts)
        assert all(item["status"] == "待人工判定" for item in drafts)
        # 幂等键与批次同源（spec §2④）
        assert stub.requests[0]["headers"]["idempotency-key"] == body["batch_ref"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# ② 降级批导出标注（三处可见之第三处）
# ---------------------------------------------------------------------------


def _two_rows():
    return [make_row("CS-R01", VERDICT_PASS, "S1"), make_row("CS-R02", VERDICT_FAIL, "S2")]


def test_degraded_patch_export_annotation():
    """semantics 侧：降级批补丁自带导出标注字段（degraded/reason/affected/note）。"""
    patch = build_degraded_batch_patch(degraded_reason="模型不可达（E_MODEL_READ_TIMEOUT 终态）")
    annotation = patch.export_annotation
    assert annotation["degraded"] is True
    assert "模型不可达" in annotation["degraded_reason"]
    assert "CS-R14" in annotation["affected_clauses"]
    assert annotation["note"]


def test_export_with_degraded_annotation_csv(tmp_path):
    """csv 底稿：提供降级标注时列尾追加「批次降级 / 降级说明」并逐行标注。"""
    patch = build_degraded_batch_patch(degraded_reason="模型不可达")
    rows = _two_rows()
    target = write_workbook_csv(tmp_path / "wb.csv", rows, {}, degraded_annotation=patch.export_annotation)
    with io.open(target.path, encoding="utf-8-sig", newline="") as handle:
        table = list(csv.reader(handle))
    header = table[0]
    assert header[-2:] == ["批次降级", "降级说明"]
    assert header == list(WORKBOOK_COLUMNS_DEGRADED)
    data_rows = [row for row in table[1:] if row and not row[0].startswith("#")]
    assert data_rows
    for row in data_rows:
        assert row[-2] == "是"
        assert "模型不可达" in row[-1]


def test_export_with_degraded_annotation_xlsx(tmp_path):
    """xlsx 底稿：同样追加两列（openpyxl 读回断言）。"""
    from openpyxl import load_workbook

    patch = build_degraded_batch_patch(degraded_reason="模型不可达")
    rows = _two_rows()
    target = write_workbook_xlsx(tmp_path / "wb.xlsx", rows, {}, degraded_annotation=patch.export_annotation)
    sheet = load_workbook(target.path)["核查底稿"]
    header = [cell.value for cell in sheet[1]]
    assert header[-2:] == ["批次降级", "降级说明"]
    body_row = [cell.value for cell in sheet[2]]
    assert body_row[-2] == "是"
    assert "模型不可达" in body_row[-1]


def test_export_without_annotation_unchanged(tmp_path):
    """回归：不提供降级标注时列集与既有一致（test_reporting 既有断言不受影响）。"""
    rows = _two_rows()
    target = write_workbook_csv(tmp_path / "wb_plain.csv", rows, {})
    with io.open(target.path, encoding="utf-8-sig", newline="") as handle:
        header = next(csv.reader(handle))
    assert header == list(WORKBOOK_COLUMNS)
    assert WORKBOOK_COLUMNS_DEGRADED == WORKBOOK_COLUMNS + ("批次降级", "降级说明")