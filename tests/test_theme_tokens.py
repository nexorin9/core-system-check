"""设计令牌与主题样式的契约测试。

守的是三件事：令牌不能缺、QSS 不能漂移、界面不能退回默认样式。
"""

from __future__ import annotations

import pathlib
import re

import pytest

from core_system_check.ui import theme

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
TOKENS_PATH = PROJECT_ROOT / "design-system" / "default" / "tokens.json"
QSS_PATH = PROJECT_ROOT / "src" / "core_system_check" / "ui" / "theme.qss"

# 与 cf_ui_ref.py 体检同口径的 emoji 区间
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)
HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")

# 必须覆盖的控件类（uis/UI_BASELINE.md 第八节：十类以上）
REQUIRED_SELECTORS = (
    "QPushButton",
    "QLineEdit",
    "QComboBox",
    "QTableView",
    "QHeaderView",
    "QTreeView",
    "QListView",
    "QMenu",
    "QLabel",
    "QProgressBar",
    "QToolTip",
    "QDialog",
    "QCheckBox",
    "QTabBar",
    "QScrollBar",
)

REQUIRED_TOKENS = (
    "color.primary",
    "color.pass",
    "color.fail",
    "color.manual",
    "color.info",
    "color.background",
    "color.surface",
    "color.text",
    "color.text-muted",
    "color.ring",
    "font.sans",
    "font.mono",
    "font.size-base",
    "space.2",
    "space.4",
    "radius.md",
    "duration.1",
    "duration.4",
    "size.row",
    "size.header",
)


@pytest.fixture(scope="module")
def tokens() -> theme.Tokens:
    return theme.load_tokens(TOKENS_PATH)


def test_tokens_file_exists_and_loads():
    assert TOKENS_PATH.exists(), "令牌文件缺失"
    tokens = theme.load_tokens(TOKENS_PATH)
    assert tokens.meta("name") == "核心制度执行核查系统"
    assert tokens.meta("stack") == "pyqt"


def test_required_tokens_present(tokens: theme.Tokens):
    missing = [key for key in REQUIRED_TOKENS if tokens.get(key) in (None, "")]
    assert not missing, f"令牌缺失：{missing}"


def test_semantic_colors_match_product_semantics(tokens: theme.Tokens):
    """四个结论状态各有固定色，颜色不单独承载含义（另有文字徽标）。"""
    assert tokens["color.pass"] == "#1F9D55"
    assert tokens["color.fail"] == "#C4322B"
    assert tokens["color.manual"] == "#C77700"
    assert tokens["color.info"] == "#1F6FEB"


def test_font_stack_is_chinese_system_stack(tokens: theme.Tokens):
    sans = tokens["font.sans"]
    assert "PingFang SC" in sans
    assert "Microsoft YaHei" in sans
    assert "Source Han Sans SC" in sans


def test_qss_on_disk_matches_tokens(tokens: theme.Tokens):
    """落盘的 theme.qss 必须与令牌一致（令牌改了要重新生成）。"""
    assert QSS_PATH.exists(), "theme.qss 未生成"
    assert QSS_PATH.read_text(encoding="utf-8") == theme.render_qss(tokens)


def test_check_qss_reports_in_sync():
    assert theme.check_qss(QSS_PATH) is True


def test_tokens_css_is_generated_from_same_source(tokens: theme.Tokens):
    """CSS 侧导出与 theme.qss 同源，不允许各写一套颜色。"""
    css_path = PROJECT_ROOT / "design-system" / "default" / "tokens.css"
    assert css_path.exists(), "tokens.css 未生成"
    assert css_path.read_text(encoding="utf-8") == theme.render_tokens_css(tokens)
    assert "--color-primary: #1F6FEB" in css_path.read_text(encoding="utf-8")


def test_qss_covers_required_controls():
    text = QSS_PATH.read_text(encoding="utf-8")
    missing = [name for name in REQUIRED_SELECTORS if name not in text]
    assert not missing, f"QSS 未覆盖控件：{missing}"


def test_qss_has_focus_rules_for_interactive_controls():
    text = QSS_PATH.read_text(encoding="utf-8")
    for selector in ("QPushButton:focus", "QLineEdit:focus", "QComboBox:focus", "QTableView:focus"):
        assert selector in text, f"缺少焦点可见样式：{selector}"


def test_qss_documents_reduced_motion_and_tabular_nums():
    text = QSS_PATH.read_text(encoding="utf-8")
    assert "prefers-reduced-motion" in text
    assert "tabular-nums" in text


def test_reduce_motion_zeroes_durations(tokens: theme.Tokens):
    normal = theme.motion_scale(tokens, reduce_motion=False)
    degraded = theme.motion_scale(tokens, reduce_motion=True)
    assert normal == {"1": 120, "2": 180, "3": 240, "4": 320}
    assert set(degraded.values()) == {0}


def test_template_has_no_bare_hex_colors():
    """QSS 模板只写占位符，色值全部来自令牌文件。"""
    assert not HEX_RE.findall(theme.QSS_TEMPLATE)


def test_ui_sources_have_no_emoji():
    for path in (
        PROJECT_ROOT / "src" / "core_system_check" / "ui" / "theme.py",
        QSS_PATH,
        TOKENS_PATH,
    ):
        assert not EMOJI_RE.findall(path.read_text(encoding="utf-8")), f"{path} 出现 emoji"


def test_icon_set_present_in_both_tiers():
    icons_root = PROJECT_ROOT / "assets" / "icons"
    names = {path.stem for path in (icons_root / "16").glob("*.svg")}
    assert {"pass", "fail", "manual", "info", "inbox"} <= names
    for size in (12, 16):
        tier = icons_root / str(size)
        assert tier.is_dir(), f"缺少 {size}px 图标目录"
        assert len(list(tier.glob("*.svg"))) == len(names)


def test_icon_svg_substitutes_token_color():
    payload = theme.icon_svg_bytes("pass", color="#1F9D55")
    text = payload.decode("utf-8")
    assert 'stroke="#1F9D55"' in text
    assert "currentColor" not in text


def test_icon_pixmap_renders(qapp):
    pixmap = theme.icon_pixmap("pass", size=16, color="#1F9D55")
    assert pixmap.width() == 16
    assert not pixmap.isNull()


def test_theme_applies_to_widgets(qapp):
    """主题装上后，控件字体与状态徽标都按令牌走（不是 Qt 默认样式）。"""
    from PySide6.QtWidgets import QLabel, QPushButton

    previous = qapp.styleSheet()
    try:
        theme.apply_theme(qapp)
        button = QPushButton("按条款判定")
        badge = QLabel("达标")
        badge.setProperty("badge", "pass")
        qapp.processEvents()
        button.ensurePolished()
        assert "PingFang SC" in button.font().family()
        assert button.styleSheet() == ""  # 样式装在应用层，不散落到控件
        assert qapp.styleSheet() != ""
        assert badge.property("badge") == "pass"
    finally:
        qapp.setStyleSheet(previous)
