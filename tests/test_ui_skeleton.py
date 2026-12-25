# -*- coding: utf-8 -*-
"""任务 4 验收测试：视觉骨架（主屏灰度布局与七态齐备，不接业务逻辑）。

覆盖（task.json id 4 · steps 6/7）：

* 五分区存在且尺寸非 0（顶部数值条 / 批次队列 / 判定表 / 证据面板 / 趋势区）；
* 焦点态存在：关键交互控件 focusPolicy 非 NoFocus + QSS 含 :focus 规则；
* 七态齐备：默认/悬停/按下/禁用由 QSS 覆盖；加载骨架（占位行 + indeterminant
  进度条）；空态与错态文案可切换且具体到下一步动作；
* 图标为 SVG 而非 emoji：渲染出非空 QPixmap；ui/ 新增源码扫描无 emoji
  （与 cf_ui_ref.py 同口径的区段正则）；
* 无裸色值：ui/ 新增源码不出现十六进制色值（色值只允许在 theme.py 令牌
  字典与 theme.qss）；另加裸间距/裸尺寸扫描（setSpacing/setFixedWidth 等
  只允许 0 字面量——1px/100% 例外在绘制层，不经这些入口）；
* 分页接口：page_size=100，>200 行分页控件出现且切片正确；
* 一屏一个主角：全屏唯一 primary 按钮；判定表 stretch 大于配角分区；
* 离屏渲染截图落 out/ui-skeleton.png（1440×900）。
"""

from __future__ import annotations

import os
import pathlib
import re

# 必须在 import PySide6 之前设好（测试不依赖外部环境变量）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QListWidget, QPushButton

from core_system_check.ui import layout, theme
from core_system_check.ui.main_window import MainWindow, skeleton_verdict_rows
from core_system_check.ui.verdict_table import EMPTY_TEXT, VerdictViewRow

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
UI_DIR = PROJECT_ROOT / "src" / "core_system_check" / "ui"

# 本任务新增的 ui/ 源码（裸值扫描范围；theme.py / theme.qss 是令牌层，豁免）
NEW_UI_SOURCES = (
    "layout.py",
    "batch_queue.py",
    "verdict_table.py",
    "evidence.py",
    "trend.py",
    "main_window.py",
)

# 与 cf_ui_ref.py --audit 同口径的 emoji 区段（箭头 U+2190-21FF 不算 emoji）
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)
HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
# setSpacing(N) / setFixedWidth(N) / setContentsMargins(...) 等几何入口的整数字面量
GEOMETRY_CALL_RE = re.compile(
    r"set(Spacing|FixedWidth|MinimumWidth|MinimumHeight|MaximumWidth|ContentsMargins)\(([^)]*)\)"
)


@pytest.fixture
def window(qapp, qtbot):
    """装上主题、显示主窗口（1440×900），等待暴露完成。"""
    previous = qapp.styleSheet()
    theme.apply_theme(qapp)
    win = MainWindow()
    win.resize(1440, 900)
    win.show()
    qtbot.waitExposed(win)
    qapp.processEvents()
    yield win
    win.close()
    qapp.setStyleSheet(previous)


# ---------------------------------------------------------------------------
# 分区与主角
# ---------------------------------------------------------------------------


def test_five_panels_present_and_sized(window):
    """五个分区 widget 均存在且尺寸非 0。"""
    panels = {
        "顶部数值条": window.metric_bar(),
        "批次队列": window.batch_queue,
        "判定表": window.verdict_panel,
        "证据面板": window.evidence_panel,
        "趋势区": window.trend_panel,
    }
    for name, widget in panels.items():
        assert widget is not None, f"{name}分区缺失"
        assert widget.width() > 0 and widget.height() > 0, f"{name}分区尺寸非 0 失败"
    # 左侧批次队列固定 240px（size.sidebar 令牌）
    assert window.batch_queue.width() == layout.px("size.sidebar") == 240
    # 一屏一个主角：判定表占最大 stretch（2 > 证据 1 > 队列 0）
    assert window.verdict_panel.width() > window.evidence_panel.width()
    assert window.verdict_panel.width() > window.batch_queue.width()


def test_only_one_primary_button(window):
    """主按钮每屏只一个（「按条款判定」primary，其余 secondary）。"""
    primaries = [
        button
        for button in window.findChildren(QPushButton)
        if button.property("variant") == "primary"
    ]
    assert len(primaries) == 1
    assert primaries[0].text() == "按条款判定"


# ---------------------------------------------------------------------------
# 七态
# ---------------------------------------------------------------------------


def test_focus_visible_on_interactive_controls(window, qapp):
    """焦点态存在：关键交互控件可 tab 聚焦 + QSS 含 :focus 规则。"""
    focusables = [
        window.primary_button(),
        window.verdict_panel.table_view(),
        window.batch_queue.findChild(QListWidget),
        window.verdict_panel.overlay_action_button(),
        window.evidence_panel.text_block(),
    ]
    for widget in focusables:
        assert widget is not None
        assert widget.focusPolicy() != Qt.FocusPolicy.NoFocus, (
            f"{widget} 不可聚焦——焦点态无从谈起"
        )
    style = qapp.styleSheet()
    for selector in ("QPushButton:focus", "QLineEdit:focus", "QComboBox:focus", "QTableView:focus"):
        assert selector in style, f"缺少焦点可见样式：{selector}"


def test_qss_covers_button_states(qapp):
    """默认/悬停/按下/禁用四态由 QSS 覆盖（焦点态见上一条）。"""
    theme.apply_theme(qapp)
    style = qapp.styleSheet()
    for state in (":hover", ":pressed", ":disabled", ":focus"):
        assert f"QPushButton{state}" in style, f"按钮缺 {state} 态样式"
    assert 'QPushButton[variant="primary"]' in style


def test_loading_skeleton_state(window, qapp):
    """加载骨架：表格占位行 + 顶部进度条 indeterminant。"""
    window.show_loading()
    qapp.processEvents()
    assert window.progress_bar().isVisible()
    # indeterminant：range(0, 0)
    assert window.progress_bar().minimum() == 0
    assert window.progress_bar().maximum() == 0
    model = window.verdict_panel.model()
    assert model.rowCount() == model.SKELETON_ROWS > 0
    # 骨架行不给出假结论：显示占位符
    assert model.data(model.index(0, 0), Qt.ItemDataRole.DisplayRole) in ("····", "—")


def test_empty_and_error_text_switchable(window, qapp):
    """空态与错态文案可切换，且具体到下一步动作。"""
    # 空态
    window.show_empty()
    qapp.processEvents()
    label = window.verdict_panel.overlay_text_label()
    assert label.text() == EMPTY_TEXT
    assert "本月还没有投递记录" in label.text()
    assert "把病区导出的 xlsx 拖进来" in label.text()
    assert "从 EMR 取数" in label.text()
    assert window.verdict_panel.overlay_action_button().text() == "从 EMR 取数"
    assert window.verdict_panel.overlay_text_label().isVisible()

    # 错态
    window.show_error("E_HTTP_401")
    qapp.processEvents()
    assert "取数失败：E_HTTP_401" in label.text()
    assert "已保留上次结果" in label.text()
    assert "重试" in label.text()
    assert window.verdict_panel.overlay_action_button().text() == "重试"

    # 满数据态：覆盖层收起
    window.show_data(skeleton_verdict_rows())
    qapp.processEvents()
    assert not window.verdict_panel.overlay_text_label().isVisible()
    assert window.verdict_panel.model().rowCount() == len(skeleton_verdict_rows())


def test_data_state_updates_pending_metric(window, qapp):
    """满数据态：待人工数值随占位行更新（视图级计数，不接判定业务）。"""
    from PySide6.QtWidgets import QLabel

    rows = skeleton_verdict_rows()
    window.show_data(rows)
    qapp.processEvents()
    expected_pending = sum(1 for row in rows if row.badge == "manual")
    metric_texts = [label.text() for label in window.metric_bar().findChildren(QLabel)]
    assert str(expected_pending) in metric_texts


# ---------------------------------------------------------------------------
# 图标与裸值纪律
# ---------------------------------------------------------------------------


def test_icons_are_svg_not_emoji(window, qapp):
    """图标为 SVG 而非 emoji：渲染出非空 QPixmap（12/16 两档）+ 面板图标位有图。"""
    for size in (12, 16):
        pixmap = theme.icon_pixmap("run", size=size)
        assert not pixmap.isNull()
        assert pixmap.width() == size
    # 空态覆盖层的图标位渲染出了非空 SVG 图（inbox 图标）
    window.show_empty()
    qapp.processEvents()
    from PySide6.QtWidgets import QLabel

    overlay_icons = [
        label.pixmap()
        for label in window.verdict_panel.overlay_text_label().parent().findChildren(QLabel)
        if not label.pixmap().isNull()
    ]
    assert overlay_icons, "空态覆盖层没有渲染出图标"


def test_ui_sources_have_no_emoji():
    """源码扫描：新增 ui/ 源码无 emoji 字符（与 cf_ui_ref 同口径正则）。"""
    for name in NEW_UI_SOURCES:
        text = (UI_DIR / name).read_text(encoding="utf-8")
        assert not EMOJI_RE.findall(text), f"{name} 出现 emoji 字符"


def test_ui_sources_have_no_bare_hex_colors():
    """无裸色值：十六进制色值只允许出现在 theme.py 令牌字典与 theme.qss。"""
    for name in NEW_UI_SOURCES:
        text = (UI_DIR / name).read_text(encoding="utf-8")
        assert not HEX_RE.findall(text), f"{name} 出现裸色值"
    # 对照组：令牌真源确实持有裸色值（证明扫描口径没扫错文件）
    token_values = "".join(theme.load_tokens().as_dict().values())
    assert HEX_RE.search(token_values), "令牌表里竟没有色值——扫描口径有问题"


def test_ui_sources_have_no_bare_geometry_literals():
    """无裸间距/裸尺寸：几何入口只允许 0 字面量（1px/100% 例外在绘制层）。"""
    import PySide6.QtGui  # noqa: F401  （确保 Qt 已加载，扫描不依赖窗口）

    for name in NEW_UI_SOURCES:
        text = (UI_DIR / name).read_text(encoding="utf-8")
        for match in GEOMETRY_CALL_RE.finditer(text):
            # 字符串参数里的数字（如 px("space.4") 的令牌名）不是几何字面量
            arguments = re.sub(r'"[^"]*"', '""', match.group(2))
            for token in re.findall(r"-?\d+(?:\.\d+)?", arguments):
                assert float(token) == 0.0, f"{name} 出现裸几何字面量：{match.group(0)}"


# ---------------------------------------------------------------------------
# 分页接口（>200 行分页，每页 100）
# ---------------------------------------------------------------------------


def test_pagination_interface(window, qapp):
    """page_size=100；>200 行分页控件出现且按页切片。"""
    model = window.verdict_panel.model()
    assert model.page_size == 100

    many = [
        VerdictViewRow(
            clause_code=f"CS-R{i % 18 + 1:02d}",
            badge="pass",
            badge_text="达标",
            basis_summary="依据条文摘要占位",
            evidence_lines=str(100 + i),
            fixability="auto",
            decision_path="解析 → 实体绑定 → 规则",
        )
        for i in range(250)
    ]
    window.show_data(many)
    qapp.processEvents()
    assert model.is_pagination_active()
    assert model.page_count() == 3
    assert model.rowCount() == 100  # 第 1 页只渲染 100 行
    assert window.verdict_panel.pagination_bar().isVisible()
    model.set_page(2)
    qapp.processEvents()
    assert model.rowCount() == 50  # 第 3 页余 50 行

    # ≤200 行：分页控件收起
    window.show_data(skeleton_verdict_rows())
    qapp.processEvents()
    assert not model.is_pagination_active()
    assert model.page_count() == 1
    assert not window.verdict_panel.pagination_bar().isVisible()


# ---------------------------------------------------------------------------
# 截图（任务 4 步骤 7）
# ---------------------------------------------------------------------------


def test_screenshot_saved_with_sized_panels(qapp, qtbot):
    """离屏渲染主窗口截图落 out/ui-skeleton.png；各区尺寸非 0。"""
    import capture_ui_skeleton

    out, win, _app = capture_ui_skeleton.capture()
    try:
        assert out.exists(), f"截图未落盘：{out}"
        assert out.stat().st_size > 0
        assert win.width() == 1440 and win.height() == 900
        for widget in (
            win.metric_bar(),
            win.batch_queue,
            win.verdict_panel,
            win.evidence_panel,
            win.trend_panel,
        ):
            assert widget.width() > 0 and widget.height() > 0
    finally:
        win.close()
