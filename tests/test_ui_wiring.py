# -*- coding: utf-8 -*-
"""任务 13 验收测试：批次队列 + 逐条款判定表接线（界面装配 2/6）。

覆盖（task.json id 13 · steps 1–5）：

* 批次队列能选中并切换：选中后判定表行与顶部数值随之变化（造两批不同数据）；
* 判定表列顺序与内容正确：对照 :data:`LEDGER_COLUMNS` 列定义 + 确认状态列；
* 数值可追溯到真实数据：条款总数 18（国卫医发〔2018〕8号）+ 诚实注明
  「目录可判定条款 14 条（CS-R01–R14），CS-R15–R19 显式留白」；达成率与
  待人工数从当前批次判定行实算（分母只计已判定）；
* 分页在 200 行以上生效：tests/scale 真实数据跑批 → 6272 行 → 每页 100；
* 示例批次载入后满数据非空态（首屏有数据的真实工作台）；
* 界面无裸色值无 emoji（源码扫描，与 test_ui_skeleton 同口径，覆盖新增文件）；
* 任务 51 机制：焦点可见 tab 序遍历 / 减弱动效开关四档时长归零 /
  长任务三档反馈（缩放阈值验证骨架→进度条→分步日志切换）。

Qt 纪律：``QT_QPA_PLATFORM=offscreen`` 在 import PySide6 之前设好。
"""

from __future__ import annotations

import os
import pathlib
import re
import time
from datetime import date

# 必须在 import PySide6 之前设好（测试不依赖外部环境变量）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton

from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    EvidenceRef,
    VerdictRow,
)
from core_system_check.reporting.ledger import LEDGER_COLUMNS
from core_system_check.store.repo import (
    STATE_PENDING_FETCH,
    BatchRepository,
    VerdictRepository,
)
from core_system_check.ui import theme
from core_system_check.ui.batch_queue import state_badge_icon
from core_system_check.ui.main_window import CLAUSE_NOTE, MainWindow
from core_system_check.ui.verdict_table import CONFIRM_COLUMN_HEADER
from core_system_check.ui.workbench import (
    CONFIRM_STATE_LABELS,
    STATE_BADGE_TOKENS,
    BatchJob,
    BatchRunReport,
    Workbench,
)
from core_system_check.workflow.states import (
    ACTION_FETCH_DONE,
    ACTION_JUDGE_DONE,
    BatchStateMachine,
)

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
UI_DIR = PROJECT_ROOT / "src" / "core_system_check" / "ui"
SAMPLES_DIR = PROJECT_ROOT / "tests" / "samples"
SCALE_DIR = PROJECT_ROOT / "tests" / "scale"

EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)
HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
GEOMETRY_CALL_RE = re.compile(
    r"set(Spacing|FixedWidth|MinimumWidth|MinimumHeight|MaximumWidth|ContentsMargins)\(([^)]*)\)"
)


# ---------------------------------------------------------------------------
# fixtures 与数据工厂
# ---------------------------------------------------------------------------


@pytest.fixture
def workbench(tmp_path):
    """隔离状态库 + 投递目录 + 降级状态文件（不碰产品 data/）。"""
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
    """装上主题、接状态库、显示主窗口（1440×900）。"""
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
    theme.set_reduce_motion(False)


def verdict_row(
    clause_code: str = "CS-R01",
    verdict: str = VERDICT_PASS,
    *,
    ward_code: str = "WARD01",
    staff_id: str = "10023",
    staff_name: str = "张伟",
    day: str = "2026-03-02",
    reason_code: str = "",
    evidence: tuple = (),
    operator_params: dict | None = None,
) -> VerdictRow:
    """合成判定行（测试数据层替身；字段口径与引擎产物一致）。"""
    return VerdictRow(
        clause_code=clause_code,
        basis_doc="domain/corpus/records/core_systems_18.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        basis_text="工作日每天至少查房2次",
        ward_code=ward_code,
        staff_id=staff_id,
        staff_name=staff_name,
        day=date.fromisoformat(day),
        is_workday=True,
        verdict=verdict,
        reason_code=reason_code,
        observed_count=2,
        threshold=2,
        fixability="manual",
        rule_set_version="v1",
        source_file="ward_round_export.csv",
        evidence=evidence,
        operator_params=operator_params if operator_params is not None else {"阈值": 2},
        decision_path=("解析", "实体绑定", "规则"),
    )


def make_batch(wb: Workbench, ward: str, period: str, rows, *, degraded: bool = False):
    """直接落一批判定行并推进到「待科室确认」（跳过取数/判定流水线）。"""
    conn = wb.conn
    batch = BatchRepository(conn).get_or_create(ward, period, "v1", state=STATE_PENDING_FETCH)
    VerdictRepository(conn).replace_for_batch(batch.batch_ref, rows)
    machine = BatchStateMachine(conn)
    machine.advance(batch.batch_ref, ACTION_FETCH_DONE, commit=False)
    machine.advance(batch.batch_ref, ACTION_JUDGE_DONE, commit=False)
    if degraded:
        machine.set_flags(batch.batch_ref, degraded=True, commit=False)
    conn.commit()
    return batch


def wait_for(qtbot, predicate, timeout_ms: int = 20000) -> None:
    """等待条件成立（worker 线程信号回主线程后断言）。"""
    qtbot.waitUntil(predicate, timeout=timeout_ms)


# ---------------------------------------------------------------------------
# 任务 13 步骤 1：批次队列选中切换
# ---------------------------------------------------------------------------


def test_batch_selection_switches_table_and_metrics(window, qtbot, workbench):
    """选中批次 → 判定表行与顶部数值即时切换（两批不同数据）。"""
    batch_a = make_batch(
        workbench,
        "WARD01",
        "2026-03",
        [
            verdict_row(verdict=VERDICT_PASS, staff_id="10023", day="2026-03-02"),
            verdict_row(verdict=VERDICT_PASS, staff_id="10023", day="2026-03-03"),
            verdict_row(verdict=VERDICT_FAIL, staff_id="10024", day="2026-03-02"),
            verdict_row(verdict=VERDICT_PENDING, staff_id="10024", day="2026-03-03"),
        ],
    )
    batch_b = make_batch(
        workbench,
        "WARD02",
        "2026-03",
        [
            verdict_row(clause_code="CS-R02", verdict=VERDICT_FAIL, ward_code="WARD02", day="2026-03-05"),
            verdict_row(clause_code="CS-R02", verdict=VERDICT_FAIL, ward_code="WARD02", day="2026-03-06"),
        ],
    )
    window.refresh_batches()
    qtbot.waitExposed(window)

    queue = window.batch_queue
    assert queue.list_widget().count() == 2
    # 队列条目内容：病区 / 期间 / 状态 / 达成率 / 待人工数
    texts = [queue.list_widget().item(i).text() for i in range(queue.list_widget().count())]
    assert any("WARD01" in t and "2026-03" in t for t in texts)
    assert any("WARD02" in t for t in texts)
    assert any("待科室确认" in t for t in texts)  # 6 态中文
    assert any("达成 67%" in t for t in texts)  # WARD01 批：2 达标 / 3 已判定
    # 状态徽标走语义四色：待科室确认 → manual 令牌色图标（非空）
    icon = state_badge_icon("manual")
    assert not icon.isNull()
    assert STATE_BADGE_TOKENS["待科室确认"] == "manual"

    # 刷新后默认选中第一批：判定表 4 行、达成率 67%（2 达标 / 3 已判定）、待人工 1
    window.batch_queue.select_batch(batch_a.batch_ref)
    wait_for(qtbot, lambda: window.verdict_panel.model().rowCount() == 4)
    assert window._card_rate._value_label.text() == "67%"
    assert window._card_pending._value_label.text() == "1"

    # 切换到第二批：判定表 2 行、达成率 0%、待人工 0
    window.batch_queue.select_batch(batch_b.batch_ref)
    wait_for(qtbot, lambda: window.verdict_panel.model().rowCount() == 2)
    assert window._card_rate._value_label.text() == "0%"
    assert window._card_pending._value_label.text() == "0"
    assert window.batch_queue.selected_batch_ref() == batch_b.batch_ref

    # 选中即切换：on_batch_selected 直调同样生效（信号路径已覆盖）
    window.on_batch_selected(batch_a.batch_ref)
    wait_for(qtbot, lambda: window.verdict_panel.model().rowCount() == 4)
    assert window._card_rate._value_label.text() == "67%"


def test_batch_rate_denominator_counts_decided_only(window, workbench):
    """达成率口径复核：分母只计已判定（达标 + 不达标），待人工与豁免单列。"""
    make_batch(
        workbench,
        "WARD01",
        "2026-03",
        [
            verdict_row(verdict=VERDICT_PASS),
            verdict_row(verdict=VERDICT_PASS, day="2026-03-03"),
            verdict_row(verdict=VERDICT_FAIL, staff_id="10024", day="2026-03-02"),
            verdict_row(verdict=VERDICT_PENDING, staff_id="10024", day="2026-03-03"),
        ],
    )
    window.refresh_batches()
    ref = workbench.list_batches()[0].batch_ref
    metrics = workbench.metrics_for(ref)
    # 已判定 = 2 达标 + 1 不达标 = 3；达成率 = 2/3 ≈ 67%
    assert metrics.decided == 3
    assert metrics.pending_manual == 1
    assert metrics.rate_text == "67%"


# ---------------------------------------------------------------------------
# 任务 13 步骤 2：判定表列序与内容（对照 VerdictLedger 列定义）
# ---------------------------------------------------------------------------


def test_ledger_columns_match_ledger_definition(window, qtbot, workbench):
    """真实模式列序 = LEDGER_COLUMNS + 确认状态列；单元格内容经 qt_value 一致。"""
    rows = [
        verdict_row(verdict=VERDICT_PASS),
        verdict_row(verdict=VERDICT_FAIL, staff_id="10024", day="2026-03-03"),
        verdict_row(
            clause_code="",
            verdict=VERDICT_PENDING,
            staff_id="10025",
            day="2026-03-04",
            reason_code="E_SOURCE_CONFLICT",
            evidence=(EvidenceRef("ward_round_export.csv", 15, "冲突记录原文", "RD20260304009"),),
            operator_params={"拒判节点": "解析", "拒判原因": "口径冲突", "记录编号": "RD20260304009"},
        ),
    ]
    batch = make_batch(workbench, "WARD01", "2026-03", rows)
    window.refresh_batches()
    window.on_batch_selected(batch.batch_ref)
    wait_for(qtbot, lambda: window.verdict_panel.model().rowCount() == 3)

    model = window.verdict_panel.model()
    ledger = model.ledger
    assert ledger is not None
    # 列序与表头对照 VerdictLedger 列定义（7 列）+ 确认状态列（任务 50）
    assert model.columnCount() == len(LEDGER_COLUMNS) + 1
    headers = [model.headerData(i, Qt.Orientation.Horizontal) for i in range(model.columnCount())]
    assert headers[: len(LEDGER_COLUMNS)] == [col.header for col in LEDGER_COLUMNS]
    assert headers[-1] == CONFIRM_COLUMN_HEADER == "确认状态"

    # 单元格内容逐列对照 ledger.qt_value(display)
    for row_index in range(3):
        for col_index, col in enumerate(LEDGER_COLUMNS):
            value = model.data(model.index(row_index, col_index), Qt.ItemDataRole.DisplayRole)
            assert value == ledger.qt_value(row_index, col.key, "display"), (
                f"行{row_index} 列{col.key} 内容不一致"
            )
        # 确认状态列：无确认记录 → 「未确认」
        confirm = model.data(model.index(row_index, len(LEDGER_COLUMNS)), Qt.ItemDataRole.DisplayRole)
        assert confirm == CONFIRM_STATE_LABELS["missing"] == "未确认"

    # 对齐与字体令牌：observed_count 右对齐 + 等宽；clause_code 左对齐
    obs_col = LEDGER_COLUMNS[tuple(c.key for c in LEDGER_COLUMNS).index("observed_count")]
    align = model.data(model.index(0, tuple(c.key for c in LEDGER_COLUMNS).index("observed_count")),
                       Qt.ItemDataRole.TextAlignmentRole)
    assert align & Qt.AlignmentFlag.AlignRight
    font = model.data(model.index(0, 0), Qt.ItemDataRole.FontRole)
    assert font is not None and font.family()  # 条款号等宽字体非空

    # 拒判行如实呈现：条款号「（拒判）」+ 工具提示带冲突原因，不隐藏
    reject_index = next(
        i for i, row in enumerate(ledger.rows) if not row.clause_code
    )
    clause_cell = model.data(model.index(reject_index, 0), Qt.ItemDataRole.DisplayRole)
    assert clause_cell == "（拒判）"
    tooltip = model.data(model.index(reject_index, 0), Qt.ItemDataRole.ToolTipRole)
    assert tooltip and "E_SOURCE_CONFLICT" in tooltip and "口径冲突" in tooltip


def test_badge_spec_rendered_via_tokens(window, qtbot, workbench):
    """结论徽标：BadgeSpec 令牌名 → QColor（浅底深字），界面代码无裸色值。"""
    batch = make_batch(
        workbench, "WARD01", "2026-03",
        [verdict_row(verdict=VERDICT_FAIL)],
    )
    window.refresh_batches()
    window.on_batch_selected(batch.batch_ref)
    wait_for(qtbot, lambda: window.verdict_panel.model().rowCount() == 1)
    model = window.verdict_panel.model()
    badge_col = tuple(c.key for c in LEDGER_COLUMNS).index("verdict_badge")
    spec = model.badge_spec_at(model.index(0, badge_col))
    assert spec is not None and spec.text == VERDICT_FAIL
    tk = theme.load_tokens()
    fg = model.data(model.index(0, badge_col), Qt.ItemDataRole.ForegroundRole)
    bg = model.data(model.index(0, badge_col), Qt.ItemDataRole.BackgroundRole)
    assert fg is not None and fg.name().upper() == tk[spec.fg_token].upper()
    assert bg is not None and bg.name().upper() == tk[spec.bg_token].upper()
    assert spec.border_width_px == 2  # 左边框 2px（三重编码）
    assert spec.icon_name == "fail"  # SVG 图标名（禁 emoji）


# ---------------------------------------------------------------------------
# 任务 13 步骤 3：顶部三块数值可追溯
# ---------------------------------------------------------------------------


def test_metrics_traceable_to_real_rows(window, qtbot, workbench):
    """条款总数 18 + 诚实注明 14 条可判定；达成率/待人工从判定行实算。"""
    make_batch(
        workbench,
        "WARD01",
        "2026-03",
        [
            verdict_row(verdict=VERDICT_PASS),
            verdict_row(verdict=VERDICT_PASS, day="2026-03-03"),
            verdict_row(verdict=VERDICT_PASS, day="2026-03-04", staff_id="10024"),
            verdict_row(verdict=VERDICT_FAIL, day="2026-03-05", staff_id="10024"),
            verdict_row(verdict=VERDICT_PENDING, day="2026-03-06", staff_id="10025"),
            verdict_row(verdict=VERDICT_PENDING, day="2026-03-07", staff_id="10025"),
            verdict_row(verdict=VERDICT_EXEMPT, day="2026-03-08", staff_id="10025"),
        ],
    )
    window.refresh_batches()
    ref = workbench.list_batches()[0].batch_ref
    window.on_batch_selected(ref)
    wait_for(qtbot, lambda: window.verdict_panel.model().rowCount() == 7)

    # 条款总数：18（国卫医发〔2018〕8号 18 项）+ 提示诚实注明留白
    assert window._card_clauses._value_label.text() == "18"
    note = window._card_clauses.toolTip()
    assert "14 条" in note and "CS-R01–R14" in note
    assert "留白" in note and "CS-R15–R19" in note
    assert CLAUSE_NOTE in note
    # 达成率：3 达标 / 4 已判定 = 75%（豁免与待人工不进分母）
    assert window._card_rate._value_label.text() == "75%"
    # 待人工：2
    assert window._card_pending._value_label.text() == "2"


# ---------------------------------------------------------------------------
# 任务 13 步骤 2/5：分页在 200 行以上生效（tests/scale 真实数据）
# ---------------------------------------------------------------------------


def test_pagination_with_scale_data(window, qtbot, workbench, tmp_path):
    """scale 数据跑批 → 数千判定行 → >200 行分页每页 100 生效。"""
    inbox = tmp_path / "inbox" / "SCALEWARD" / "2026-01"
    inbox.mkdir(parents=True)
    (inbox / "round_export.csv").write_bytes((SCALE_DIR / "round_export.csv").read_bytes())
    (inbox / "ward_duty_roster.csv").write_bytes((SCALE_DIR / "duty_roster.csv").read_bytes())

    report = workbench.run_inbox_batch("SCALEWARD", "2026-01")
    assert report.verdict_rows > 200  # 真实规模数据（manifest：2700 条记录）

    window.refresh_batches()
    window.on_batch_selected(report.batch_ref)
    wait_for(qtbot, lambda: window.verdict_panel.model().row_count_total() == report.verdict_rows)

    model = window.verdict_panel.model()
    assert model.page_size == 100
    assert model.is_pagination_active()
    assert model.page_count() == -(-report.verdict_rows // 100)  # 向上取整
    assert model.rowCount() == 100  # 第 1 页只渲染 100 行
    assert window.verdict_panel.pagination_bar().isVisible()
    # 翻到最后一页：余数行
    last_page = model.page_count() - 1
    model.set_page(last_page)
    expected_last = report.verdict_rows - last_page * 100
    assert model.rowCount() == expected_last
    # 分页标签文案
    assert "每页 100 行" in window.verdict_panel.pagination_bar()._label.text()


# ---------------------------------------------------------------------------
# 任务 13 步骤 4：示例批次载入 → 满数据非空态
# ---------------------------------------------------------------------------


def test_sample_batch_loads_full_workbench(window, qtbot, workbench):
    """载入示例批次：打开即见满数据判定表（非空态），数值真实可追溯。"""
    assert window.verdict_panel.model().row_count_total() == 0
    window.load_sample_batch()
    wait_for(qtbot, lambda: window.verdict_panel.model().row_count_total() > 0)

    # 满数据非空态：覆盖层收起、判定表 28 行（样例 13 记录 → R01/R02 13 + R03/R04 2 + R14 13）
    assert not window.verdict_panel.overlay_text_label().isVisible()
    assert window.verdict_panel.model().row_count_total() == 28
    # 队列出现真实批次（病区 WARD01 · 期间 2026-03）
    texts = [
        window.batch_queue.list_widget().item(i).text()
        for i in range(window.batch_queue.list_widget().count())
    ]
    assert any("WARD01" in t and "2026-03" in t for t in texts)
    # 数值实算：样例批次 6 达标 / 10 已判定 = 60%，待人工 18，语义降级批
    assert window._card_rate._value_label.text() == "60%"
    assert window._card_pending._value_label.text() == "18"
    assert window.degraded_badge().isVisible()
    # 状态栏消息可追溯
    assert "28 行判定" in window.status_label().text()


def test_empty_queue_text_has_next_action(window, workbench):
    """队列空态文案具体到下一步动作（投递目录 / 从 EMR 取数 / 示例批次）。"""
    window.refresh_batches()  # 空库
    count_label = window.batch_queue._count_label
    text = count_label.text()
    assert "inbox/{病区}/{期间}/" in text
    assert "从 EMR 取数" in text
    assert "载入示例批次" in text


# ---------------------------------------------------------------------------
# 源码纪律扫描（与 test_ui_skeleton 同口径，覆盖新增 ui/ 文件）
# ---------------------------------------------------------------------------


def test_all_ui_sources_have_no_emoji_and_no_bare_colors():
    """ui/ 全部源码（含 workbench/watcher/__main__）无 emoji、无裸色值。"""
    sources = sorted(UI_DIR.glob("*.py"))
    assert sources, "未扫到 ui/ 源码"
    for path in sources:
        text = path.read_text(encoding="utf-8")
        assert not EMOJI_RE.findall(text), f"{path.name} 出现 emoji 字符"
        assert not HEX_RE.findall(text), f"{path.name} 出现裸色值"


def test_all_ui_sources_have_no_bare_geometry_literals():
    """ui/ 全部源码几何入口只允许 0 字面量（1px/100% 例外在绘制层）。"""
    for path in sorted(UI_DIR.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for match in GEOMETRY_CALL_RE.finditer(text):
            arguments = re.sub(r'"[^"]*"', '""', match.group(2))
            for token in re.findall(r"-?\d+(?:\.\d+)?", arguments):
                assert float(token) == 0.0, f"{path.name} 出现裸几何字面量：{match.group(0)}"


# ---------------------------------------------------------------------------
# 任务 51 机制：焦点可见 / 减弱动效 / 长任务三档反馈
# ---------------------------------------------------------------------------


def test_focus_visible_tab_order_traversal(window, qapp):
    """全部可交互元素 focusPolicy 非 NoFocus + QSS 含对应 :focus 规则。"""
    focusables = [
        window.primary_button(),
        window.batch_queue.list_widget(),
        window.batch_queue.sample_button(),
        window.verdict_panel.table_view(),
        window.verdict_panel.overlay_action_button(),
        window.verdict_panel.overlay_sample_button(),
        window.verdict_panel.confirm_button(),
        window.verdict_panel.writeback_button(),
        window.evidence_panel.text_block(),
        window.trend_panel.clause_combo(),
        window.pending_button(),
    ]
    for widget in focusables:
        if widget is None:
            continue
        assert widget.focusPolicy() != Qt.FocusPolicy.NoFocus, (
            f"{widget} 不可聚焦——焦点态无从谈起"
        )
    # 判定表分页按钮 / 撤回按钮同样可聚焦
    for button in window.verdict_panel.findChildren(QPushButton):
        assert button.focusPolicy() != Qt.FocusPolicy.NoFocus, f"{button.text()} 不可聚焦"
    style = qapp.styleSheet()
    for selector in (
        "QPushButton:focus",
        "QLineEdit:focus",
        "QComboBox:focus",
        "QTableView:focus",
        "QListView:focus",
        "QPlainTextEdit:focus",
    ):
        assert selector in style, f"缺少焦点可见样式：{selector}"


def test_reduce_motion_switch_zeroes_durations(window, qapp):
    """减弱动效开关：生效后四档动效时长归零，状态变化保留（docs/DESIGN.md §6）。"""
    assert theme.reduce_motion_enabled() is False
    normal = theme.current_motion_scale()
    assert normal == {"1": 120, "2": 180, "3": 240, "4": 320}

    action = window.motion_reduce_action()
    action.setChecked(True)
    qapp.processEvents()
    assert theme.reduce_motion_enabled() is True
    degraded = theme.current_motion_scale()
    assert set(degraded.values()) == {0}, "开关生效后动效时长未归零"
    assert "reduce-motion: on" in qapp.styleSheet()

    # 状态变化保留：切回后恢复四档时长
    action.setChecked(False)
    qapp.processEvents()
    assert theme.current_motion_scale() == normal


def test_long_job_three_tier_feedback(qapp, qtbot, workbench):
    """长任务三档反馈：>400ms 骨架、>2s 进度条、>10s 分步日志（缩放阈值验证机制）。"""
    theme.apply_theme(qapp)
    # 缩放阈值（缺省 400/2000/10000ms）：3 档反馈机制用毫秒级阈值验证
    win = MainWindow(workbench, job_thresholds_ms=(20, 50, 80))
    win.resize(1440, 900)
    win.show()
    qtbot.waitExposed(win)

    class SlowBatchJob(BatchJob):
        """替身工作线程：按时序发进度/日志信号（测试数据层替身）。"""

        def run(self):
            time.sleep(0.01)
            self.progress.emit("读取", 1, 3)
            self.log.emit("步骤一：读取投递目录")
            time.sleep(0.06)
            self.progress.emit("判定", 2, 3)
            self.log.emit("步骤二：跑判定流水线")
            time.sleep(0.08)
            self.progress.emit("落库", 3, 3)
            self.log.emit("步骤三：落库与状态推进")
            time.sleep(0.08)
            self.succeeded.emit(
                BatchRunReport(
                    batch_ref="fake", ward_code="W", period="P",
                    rule_set_version="v1", state="待科室确认", message="替身跑批完成",
                )
            )

    skeleton_shown: list[bool] = []
    progress_ticks: list = []
    orig_loading = win.show_loading
    orig_progress_tick = win._feedback_progress_tick

    def fake_loading():
        skeleton_shown.append(True)
        orig_loading()

    def fake_progress_tick():
        if win._job_running():
            progress_ticks.append(win._job_progress)
        orig_progress_tick()

    win.show_loading = fake_loading
    win._feedback_progress_tick = fake_progress_tick

    done: list = []
    job = SlowBatchJob(workbench, "inbox")
    win._begin_feedback(job, on_success=done.append, on_failure=lambda code, detail: done.append((code, detail)))
    job.start()

    # 第一档：任务仍在跑 → 骨架态出现（>20ms 阈值，任务约 230ms 才结束）
    qtbot.wait(40)
    assert skeleton_shown, "长任务未出现骨架态即时反馈"
    assert win.verdict_panel.model().rowCount() == win.verdict_panel.model().SKELETON_ROWS

    # 第二档：进度条升级为确定态（>50ms 阈值，携带 done/total）
    qtbot.wait(40)
    assert any(t is not None for t in progress_ticks), "进度条未升级为确定态"

    # 第三档 + 收尾：分步日志面板可见、日志行齐全、进度条收起
    wait_for(qtbot, lambda: bool(done), timeout_ms=10000)
    qapp.processEvents()
    assert win.log_panel().isVisible(), "长任务未显示分步日志面板"
    assert win.job_log_lines() == [
        "步骤一：读取投递目录",
        "步骤二：跑判定流水线",
        "步骤三：落库与状态推进",
    ]
    assert not win.progress_bar().isVisible()
    assert done and done[0].message == "替身跑批完成"
    win.close()


def test_fetch_error_state_when_emr_unconfigured(window, qapp, monkeypatch):
    """空态「从 EMR 取数」：凭据位未配置 → 错态给错误码 + 原因（不发请求）。"""
    monkeypatch.delenv("EMR_BASE_URL", raising=False)
    monkeypatch.delenv("EMR_API_TOKEN", raising=False)
    window.verdict_panel.overlay_action_button().click()  # 空态动作 → fetch_requested
    qapp.processEvents()
    label = window.verdict_panel.overlay_text_label()
    assert label.isVisible()
    assert "E_HTTP_401" in label.text()  # docs/DESIGN.md §4 口径：401 = 凭据位未配
    assert "EMR" in label.text()
    assert window.status_label().text()


def test_three_state_screenshots_saved(qtbot):
    """任务 51 步骤 4：三态截图（加载/空/错）落 out/（offscreen grab，1440×900）。"""
    import sys as _sys

    scripts_dir = PROJECT_ROOT / "scripts"
    if str(scripts_dir) not in _sys.path:
        _sys.path.insert(0, str(scripts_dir))
    import capture_screenshots

    out_dir = PROJECT_ROOT / "out"
    shots = capture_screenshots.capture_states(out_dir)
    assert set(shots) == {"loading", "empty", "error"}
    for name, path in shots.items():
        assert path.exists(), f"{name} 态截图未落盘：{path}"
        assert path.stat().st_size > 0
        assert path.name == f"ui-{name}.png"
    # 三态互不相同（覆盖层 z-order 修复的回归断言：空态与错态曾渲染一致）
    hashes = {
        name: __import__("hashlib").md5(path.read_bytes()).hexdigest()
        for name, path in shots.items()
    }
    assert len(set(hashes.values())) == 3, f"三态截图存在相同渲染：{hashes}"
