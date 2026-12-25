# -*- coding: utf-8 -*-
"""任务 50 验收测试：确认闸交互 + 写回进度与待写回可见（界面装配 5/6）。

覆盖（task.json id 50 · steps 1–4）：

* 逐条确认与撤回改变对应行状态且不影响他行（确认状态列 + 审计留痕）；
* 批量确认只作用于选中行（ExtendedSelection 多选）；
* 写回失败时待写回列表出现该条并带原因（httpx MockTransport 注入 5xx，
  退避超次 → pending_writeback → 错误码 + 中文处置提示；托盘计数同步）；
* QC_BASE_URL / QC_API_TOKEN 未配置 → E_WRITEBACK_NOT_CONFIGURED 不发请求
  （环境变量 monkeypatch + MockTransport 两路断言）；
* 待人工行有独立徽标（图标 + 文字三重编码，色盲不靠颜色单独承载）；
* 未确认写回被拒（403 语义提示「该判定尚未确认」）；
* 降级批三处可见（窗口徽标 / 批次摘要 / 写回拦截）。

Qt 纪律：``QT_QPA_PLATFORM=offscreen`` 在 import PySide6 之前设好。
"""

from __future__ import annotations

import os
import pathlib
from datetime import date

# 必须在 import PySide6 之前设好（测试不依赖外部环境变量）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx
import pytest
from PySide6.QtCore import QItemSelection, QItemSelectionModel, Qt

from core_system_check.engine.verdicts import (
    VERDICT_PASS,
    VERDICT_PENDING,
    VerdictRow,
)
from core_system_check.store.repo import (
    STATE_PENDING_CONFIRM,
    STATE_PENDING_FETCH,
    STATE_PENDING_JUDGE,
    BatchRepository,
    VerdictRepository,
)
from core_system_check.ui import theme
from core_system_check.ui.main_window import MainWindow
from core_system_check.ui.watcher import TrayController
from core_system_check.ui.workbench import (
    CONFIRM_STATE_LABELS,
    Workbench,
)
from core_system_check.workflow.errors import (
    E_STATE_TRANSITION_REJECTED,
    E_WRITEBACK_DEGRADED_BLOCKED,
    E_WRITEBACK_EXHAUSTED,
    E_WRITEBACK_NOT_CONFIGURED,
    E_WRITEBACK_UNCONFIRMED,
    WorkflowError,
)
from core_system_check.workflow.states import (
    ACTION_FETCH_DONE,
    ACTION_JUDGE_DONE,
    BatchStateMachine,
)
from core_system_check.store.repo import AuditRepository

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
SAMPLES_DIR = PROJECT_ROOT / "tests" / "samples"


# ---------------------------------------------------------------------------
# fixtures 与数据工厂
# ---------------------------------------------------------------------------


@pytest.fixture
def workbench(tmp_path):
    wb = Workbench(
        tmp_path / "state.db",
        inbox_dir=tmp_path / "inbox",
        samples_dir=SAMPLES_DIR,
        demotion_state_path=tmp_path / "demotion_state.json",
    )
    yield wb
    wb.conn.close()


@pytest.fixture
def window(qapp, qtbot, workbench):
    previous = qapp.styleSheet()
    theme.apply_theme(qapp)
    win = MainWindow(workbench)
    win.resize(1440, 900)
    win.show()
    qtbot.waitExposed(win)
    qapp.processEvents()
    yield win
    win.close()
    qapp.setStyleSheet(previous)


def verdict_row(
    clause_code: str = "CS-R01",
    verdict: str = VERDICT_PASS,
    *,
    ward_code: str = "WARD01",
    staff_id: str = "10023",
    day: str = "2026-03-02",
) -> VerdictRow:
    return VerdictRow(
        clause_code=clause_code,
        basis_doc="domain/corpus/records/core_systems_18.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        basis_text="工作日每天至少查房2次",
        ward_code=ward_code,
        staff_id=staff_id,
        staff_name="张伟",
        day=date.fromisoformat(day),
        is_workday=True,
        verdict=verdict,
        reason_code="",
        observed_count=2,
        threshold=2,
        fixability="manual",
        rule_set_version="v1",
        source_file="ward_round_export.csv",
        evidence=(),
        operator_params={"阈值": 2},
        decision_path=("解析", "实体绑定", "规则"),
    )


def make_batch(wb: Workbench, ward: str, period: str, rows, *, state: str = STATE_PENDING_CONFIRM):
    """落一批判定行并置指定状态（默认「待科室确认」——确认闸的前置态）。"""
    conn = wb.conn
    batch = BatchRepository(conn).get_or_create(ward, period, "v1", state=STATE_PENDING_FETCH)
    VerdictRepository(conn).replace_for_batch(batch.batch_ref, rows)
    machine = BatchStateMachine(conn)
    machine.advance(batch.batch_ref, ACTION_FETCH_DONE, commit=False)
    if state == STATE_PENDING_CONFIRM:
        machine.advance(batch.batch_ref, ACTION_JUDGE_DONE, commit=False)
    conn.commit()
    return batch


def select_rows(table, indexes):
    """多选判定行（QItemSelection 整行选择；与界面 Shift 选择等价）。"""
    model = table.model()
    if not indexes:
        return
    first, last = min(indexes), max(indexes)
    selection = QItemSelection(
        model.index(first, 0), model.index(last, model.columnCount() - 1)
    )
    table.selectionModel().select(selection, QItemSelectionModel.Select)


def confirm_column_index(model) -> int:
    return model.columnCount() - 1


def confirm_label(model, row: int) -> str:
    return model.data(
        model.index(row, confirm_column_index(model)), Qt.ItemDataRole.DisplayRole
    )


# ---------------------------------------------------------------------------
# 任务 50 步骤 1/4：逐条确认与撤回（不影响他行 + 留审计）
# ---------------------------------------------------------------------------


def test_confirm_single_row_does_not_touch_others(window, qtbot, workbench):
    """逐条确认：选中行 → 「已确认」；其余行保持「未确认」；审计留痕。"""
    rows = [
        verdict_row(staff_id="10023", day="2026-03-02"),
        verdict_row(staff_id="10024", day="2026-03-03"),
        verdict_row(staff_id="10025", day="2026-03-04"),
    ]
    batch = make_batch(workbench, "WARD01", "2026-03", rows)
    window.refresh_batches()
    window.on_batch_selected(batch.batch_ref)
    model = window.verdict_panel.model()
    assert model.rowCount() == 3

    table = window.verdict_panel.table_view()
    table.selectRow(1)
    window.verdict_panel.confirm_button().click()
    qtbot.waitUntil(lambda: confirm_label(model, 1) == "已确认", timeout=5000)

    # 只改变对应行：行 1 已确认，行 0/2 未确认
    assert confirm_label(model, 0) == CONFIRM_STATE_LABELS["missing"] == "未确认"
    assert confirm_label(model, 2) == "未确认"
    # 确认记录落库（自然键：条款 + 病区 + 工号 + 日）
    records = AuditRepository(workbench.conn).list_for_batch(batch.batch_ref)
    assert any(item.event_type == "confirm" for item in records)

    # 撤回：行 1 回到「未确认」，其余不受影响；撤回留审计
    # （确认后界面刷新会清选择——重新选中再撤回）
    table.selectRow(1)
    window.verdict_panel.withdraw_requested.emit()
    qtbot.waitUntil(lambda: confirm_label(model, 1) == "未确认", timeout=5000)
    assert confirm_label(model, 0) == "未确认"
    assert confirm_label(model, 2) == "未确认"
    records = AuditRepository(workbench.conn).list_for_batch(batch.batch_ref)
    assert any(item.event_type == "withdraw" for item in records)


def test_batch_confirm_only_selected_rows(window, qtbot, workbench):
    """批量确认只作用于选中行（多选两行 → 恰好两条确认记录）。"""
    rows = [
        verdict_row(staff_id=f"1002{i}", day=f"2026-03-0{i + 2}") for i in (3, 4, 5)
    ]
    batch = make_batch(workbench, "WARD01", "2026-03", rows)
    window.refresh_batches()
    window.on_batch_selected(batch.batch_ref)
    model = window.verdict_panel.model()

    table = window.verdict_panel.table_view()
    select_rows(table, [1, 2])  # 选中第 2、3 行（第 1 行不在选中内）
    assert window.verdict_panel.selected_ledger_rows() == [1, 2]
    window.verdict_panel.confirm_button().click()
    qtbot.waitUntil(lambda: confirm_label(model, 1) == "已确认", timeout=5000)

    assert confirm_label(model, 1) == "已确认"
    assert confirm_label(model, 2) == "已确认"
    assert confirm_label(model, 0) == "未确认"  # 未选中行不受影响
    confirmations = [
        item
        for item in AuditRepository(workbench.conn).list_for_batch(batch.batch_ref)
        if item.event_type == "confirm"
    ]
    assert len(confirmations) == 2


def test_confirm_requires_pending_confirm_state(window, qtbot, workbench):
    """确认只适用于「待科室确认」批次：其他态拒发（E_STATE_TRANSITION_REJECTED）。"""
    rows = [verdict_row()]
    batch = make_batch(
        workbench, "WARD01", "2026-03", rows, state=STATE_PENDING_JUDGE
    )
    window.refresh_batches()
    window.on_batch_selected(batch.batch_ref)
    table = window.verdict_panel.table_view()
    table.selectRow(0)
    window.verdict_panel.confirm_button().click()
    qtbot.waitUntil(
        lambda: window.verdict_panel.overlay_text_label().isVisible(), timeout=5000
    )
    text = window.verdict_panel.overlay_text_label().text()
    assert E_STATE_TRANSITION_REJECTED in text
    assert "待科室确认" in text


# ---------------------------------------------------------------------------
# 任务 50 步骤 1/4：未确认写回被拒（403 语义）
# ---------------------------------------------------------------------------


def test_writeback_rejected_when_unconfirmed(window, qtbot, workbench, monkeypatch):
    """未确认批次点写回 → 错态提示「该判定尚未确认」（E_WRITEBACK_UNCONFIRMED）。"""
    monkeypatch.setenv("QC_BASE_URL", "http://qc.invalid")
    monkeypatch.setenv("QC_API_TOKEN", "test-token")
    rows = [verdict_row(), verdict_row(staff_id="10024", day="2026-03-03")]
    batch = make_batch(workbench, "WARD01", "2026-03", rows)
    window.refresh_batches()
    window.on_batch_selected(batch.batch_ref)

    window.verdict_panel.writeback_button().click()
    qtbot.waitUntil(
        lambda: window.verdict_panel.overlay_text_label().isVisible(), timeout=5000
    )
    text = window.verdict_panel.overlay_text_label().text()
    assert E_WRITEBACK_UNCONFIRMED in text
    assert "该判定尚未确认" in text
    # 服务端闸同样拒发（不靠调用方自觉）
    with pytest.raises(WorkflowError) as exc_info:
        workbench.writeback(batch.batch_ref, sleep=lambda _s: None)
    assert exc_info.value.code == E_WRITEBACK_UNCONFIRMED
    assert "该判定尚未确认" in exc_info.value.detail


# ---------------------------------------------------------------------------
# 任务 50 步骤 2/4：写回失败 → 待写回列表 + 原因（MockTransport 5xx）
# ---------------------------------------------------------------------------


def _counting_transport(status: int, calls: list):
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status, json={"error": "ledger down"})

    return httpx.MockTransport(handler)


def test_writeback_5xx_goes_pending_with_reason(window, qtbot, workbench):
    """写回 5xx 退避超次 → 待写回列表出现该批并带错误码 + 处置提示；托盘计数同步。"""
    calls: list = []
    transport = _counting_transport(500, calls)
    rows = [verdict_row(), verdict_row(staff_id="10024", day="2026-03-03")]
    batch = make_batch(workbench, "WARD01", "2026-03", rows)
    # 全部确认（写回前置闸）
    workbench.confirm_rows(batch.batch_ref, workbench.verdict_rows(batch.batch_ref))

    from core_system_check.workflow.writeback import QcLedgerClient

    qc_client = QcLedgerClient(
        base_url="http://qc.invalid", token="test-token", transport=transport
    )
    outcome = workbench.writeback(
        batch.batch_ref, client=qc_client, sleep=lambda _s: None
    )
    assert outcome.ok is False
    assert outcome.pending is True
    assert outcome.error_code == E_WRITEBACK_EXHAUSTED
    assert len(calls) == 3  # 首试 + 退避重试 ≤2 次
    # 批次置 pending_writeback 标记位
    record = workbench.get_batch(batch.batch_ref)
    assert record.pending_writeback is True
    assert workbench.pending_writeback_count() == 1

    # 界面：刷新后队列条目带「待写回」标记；状态栏计数按钮同步
    window.refresh_batches()
    texts = [
        window.batch_queue.list_widget().item(i).text()
        for i in range(window.batch_queue.list_widget().count())
    ]
    assert any("待写回" in t for t in texts)
    assert window.pending_button().text() == "待写回：1"

    # 待写回清单：错误码 + 中文处置提示（errors 登记表 action）
    menu = window.pending_writeback_menu()
    menu_texts = [action.text() for action in menu.actions()]
    assert len(menu_texts) == 1
    assert E_WRITEBACK_EXHAUSTED in menu_texts[0]
    assert "WARD01" in menu_texts[0] and "2026-03" in menu_texts[0]
    pending_items = workbench.pending_writeback_batches()
    assert pending_items[0]["action"]  # 处置提示非空（贴工单用）

    # 托盘徽标计数同步
    tray = TrayController(workbench)
    assert tray.badge_state().pending_writeback == 1


def test_writeback_ui_path_5xx_pending(window, qtbot, workbench, monkeypatch):
    """界面路径：写回按钮 → 工作线程 → 5xx 退避超次 → 待写回计数与清单可见。"""
    monkeypatch.setenv("QC_BASE_URL", "http://qc.invalid")
    monkeypatch.setenv("QC_API_TOKEN", "test-token")
    calls: list = []
    transport = _counting_transport(500, calls)

    import core_system_check.ui.workbench as wb_mod
    from core_system_check.workflow.writeback import QcLedgerClient

    real_factory = QcLedgerClient
    monkeypatch.setattr(
        wb_mod,
        "QcLedgerClient",
        lambda **kwargs: real_factory(
            base_url="http://qc.invalid", token="test-token", transport=transport
        ),
    )
    rows = [verdict_row()]
    batch = make_batch(workbench, "WARD01", "2026-03", rows)
    workbench.confirm_rows(batch.batch_ref, rows)
    window.refresh_batches()
    window.on_batch_selected(batch.batch_ref)

    window.verdict_panel.writeback_button().click()
    # 等 UI 状态（待写回计数按钮）而非仅库标记——succeeded 信号回主线程后才刷新
    qtbot.waitUntil(lambda: window.pending_button().text() == "待写回：1", timeout=15000)
    assert len(calls) == 3  # 首试 + 退避重试 ≤2 次
    menu_texts = [action.text() for action in window.pending_writeback_menu().actions()]
    assert E_WRITEBACK_EXHAUSTED in menu_texts[0]


def test_writeback_not_configured_sends_no_request(workbench, monkeypatch):
    """QC_BASE_URL / QC_API_TOKEN 未配置 → E_WRITEBACK_NOT_CONFIGURED，不发任何请求。"""
    monkeypatch.delenv("QC_BASE_URL", raising=False)
    monkeypatch.delenv("QC_API_TOKEN", raising=False)
    calls: list = []
    transport = _counting_transport(200, calls)
    rows = [verdict_row()]
    batch = make_batch(workbench, "WARD01", "2026-03", rows)
    workbench.confirm_rows(batch.batch_ref, rows)

    from core_system_check.workflow.writeback import QcLedgerClient

    qc_client = QcLedgerClient(transport=transport)  # 凭据位缺省 → 未配置
    assert qc_client.configured is False
    with pytest.raises(WorkflowError) as exc_info:
        workbench.writeback(batch.batch_ref, client=qc_client, sleep=lambda _s: None)
    assert exc_info.value.code == E_WRITEBACK_NOT_CONFIGURED
    assert "QC_BASE_URL" in exc_info.value.detail
    assert calls == []  # 未配置 → 一个请求都不发


def test_writeback_ui_path_not_configured(window, qtbot, workbench, monkeypatch):
    """界面路径：凭据位未配置点写回 → 状态栏给错误码与处置提示（不发请求）。"""
    monkeypatch.delenv("QC_BASE_URL", raising=False)
    monkeypatch.delenv("QC_API_TOKEN", raising=False)
    rows = [verdict_row()]
    batch = make_batch(workbench, "WARD01", "2026-03", rows)
    workbench.confirm_rows(batch.batch_ref, rows)
    window.refresh_batches()
    window.on_batch_selected(batch.batch_ref)

    window.verdict_panel.writeback_button().click()
    qtbot.waitUntil(
        lambda: E_WRITEBACK_NOT_CONFIGURED in window.status_label().text(), timeout=10000
    )
    assert "处置" in window.status_label().text() or "QC_BASE_URL" in window.status_label().text()


# ---------------------------------------------------------------------------
# 任务 50 步骤 3：待人工独立徽标 + 降级批三处可见
# ---------------------------------------------------------------------------


def test_pending_manual_rows_have_distinct_badge(window, qtbot, workbench):
    """待人工行：「待人工」文字 + manual 图标 + 左边框（与规则结论不混，
    色盲不靠颜色单独承载——图标与文字双重编码）。"""
    report = workbench.run_sample_batch()
    window.refresh_batches()
    window.on_batch_selected(report.batch_ref)
    model = window.verdict_panel.model()
    ledger = model.ledger
    badge_col = next(
        i for i, col in enumerate(ledger.columns) if col.key == "verdict_badge"
    )

    pending_rows = [
        i for i, row in enumerate(ledger.rows) if row.verdict == VERDICT_PENDING
    ]
    pass_rows = [i for i, row in enumerate(ledger.rows) if row.verdict == VERDICT_PASS]
    assert pending_rows and pass_rows

    pending_spec = model.badge_spec_at(model.index(pending_rows[0], badge_col))
    pass_spec = model.badge_spec_at(model.index(pass_rows[0], badge_col))
    # 文字自带结论 + 图标名区分（不靠颜色）
    assert pending_spec.text == VERDICT_PENDING == "待人工"
    assert pending_spec.icon_name == "manual"
    assert pass_spec.text == VERDICT_PASS
    assert pass_spec.icon_name == "pass"
    assert pending_spec.icon_name != pass_spec.icon_name
    # 颜色经令牌取值（浅底深字 + 边框），无裸色值
    tk = theme.load_tokens()
    assert pending_spec.fg_token in tk and pending_spec.bg_token in tk
    assert pending_spec.border_width_px == 2


def test_degraded_batch_visible_and_writeback_blocked(window, qtbot, workbench):
    """降级批：窗口徽标 + 批次摘要可见；写回被拦截（E_WRITEBACK_DEGRADED_BLOCKED）。"""
    report = workbench.run_sample_batch()  # 语义通道未配置 → 降级批
    assert report.degraded is True
    window.refresh_batches()
    window.on_batch_selected(report.batch_ref)

    # ① 窗口徽标可见
    assert window.degraded_badge().isVisible()
    assert window.degraded_badge().text() == "降级批"
    # ② 批次摘要（队列条目）带降级标记
    texts = [
        window.batch_queue.list_widget().item(i).text()
        for i in range(window.batch_queue.list_widget().count())
    ]
    assert any("降级批" in t for t in texts)
    # ③ 写回拦截：降级批不推进、不写回（spec §9）
    rows = workbench.verdict_rows(report.batch_ref)
    workbench.confirm_rows(report.batch_ref, rows)  # 先确认（确认闸允许）
    with pytest.raises(WorkflowError) as exc_info:
        workbench.writeback(report.batch_ref, sleep=lambda _s: None)
    assert exc_info.value.code == E_WRITEBACK_DEGRADED_BLOCKED
