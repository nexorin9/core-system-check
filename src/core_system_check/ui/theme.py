"""设计令牌 → Qt 样式表生成器。

令牌真源是 ``design-system/default/tokens.json``；本模块只做一件事：把令牌渲染成
QSS 并落成 ``theme.qss``，不做任何设计判断。颜色、字号、间距、圆角在界面代码里
一律走令牌，禁止散写裸值。

Qt 的 QSS 没有 CSS 变量机制（``uis/UI_BASELINE.md`` 第八节第 2 条），因此这里的做法是
「模板占位符 + 令牌注入」：``QSS_TEMPLATE`` 里只写 ``{{color.primary}}`` 这类占位符，
真实色值在生成时才出现。业务代码与本模块的模板里都不出现裸十六进制色值。

命令行用法::

    python -m core_system_check.ui.theme --out src/core_system_check/ui/theme.qss
    python -m core_system_check.ui.theme --check    # 校验已落盘的 theme.qss 是否与令牌同步
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any, Dict, Mapping, Optional

PKG_DIR = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = PKG_DIR.parents[2]
DEFAULT_TOKENS_PATH = PROJECT_ROOT / "design-system" / "default" / "tokens.json"
DEFAULT_QSS_PATH = PKG_DIR / "theme.qss"
ICONS_DIR = PROJECT_ROOT / "assets" / "icons"

_PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z0-9._-]+)\}\}")
# SVG 里用占位符着色，加载时替换成令牌色值（Qt 的 SVG 渲染器不认 currentColor）。
_SVG_STROKE_TOKEN = "currentColor"


class TokenError(RuntimeError):
    """令牌缺失或格式不对。"""


def flatten_tokens(raw: Mapping[str, Any]) -> Dict[str, str]:
    """把嵌套令牌文件压成 ``{"color.primary": "<色值>"}`` 这样的扁平表。"""
    flat: Dict[str, str] = {}

    def walk(prefix: str, node: Any) -> None:
        if not isinstance(node, Mapping):
            return
        if "$value" in node:
            value = node["$value"]
            flat[prefix] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            return
        for key, child in node.items():
            if key.startswith("$"):
                continue
            walk(f"{prefix}.{key}" if prefix else key, child)

    for key, value in raw.items():
        if key.startswith("$"):
            continue
        if key == "meta":
            for meta_key, meta_value in value.items():
                flat[f"meta.{meta_key}"] = str(meta_value)
            continue
        walk(key, value)
    return flat


class Tokens:
    """只读令牌表。缺失键直接报错，不给默认值兜底。"""

    def __init__(self, flat: Mapping[str, str], meta: Optional[Mapping[str, Any]] = None):
        self._flat = dict(flat)
        self._meta = dict(meta or {})

    def __getitem__(self, key: str) -> str:
        try:
            return self._flat[key]
        except KeyError as exc:  # pragma: no cover - 只在令牌缺失时触发
            raise TokenError(f"令牌缺失：{key}") from exc

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        return self._flat.get(key, default)

    def meta(self, key: str, default: str = "") -> str:
        return self._meta.get(key, default)

    def as_dict(self) -> Dict[str, str]:
        return dict(self._flat)

    def __contains__(self, key: object) -> bool:
        return key in self._flat


def load_tokens(path: Optional[pathlib.Path] = None) -> Tokens:
    """读令牌文件。``path`` 缺省用项目内 ``design-system/default/tokens.json``。"""
    tokens_path = pathlib.Path(path) if path else DEFAULT_TOKENS_PATH
    if not tokens_path.exists():
        raise TokenError(f"找不到令牌文件：{tokens_path}")
    raw = json.loads(tokens_path.read_text(encoding="utf-8"))
    meta = raw.get("meta", {})
    return Tokens(flatten_tokens(raw), meta)


def render_qss(tokens: Tokens, reduce_motion: bool = False) -> str:
    """把令牌注入 QSS 模板。

    ``reduce_motion=True`` 是 ``prefers-reduced-motion`` 的 Qt 等价开关：动效时长
    令牌归零（QSS 本身没有动画时长属性，动效由 ``motion_scale`` 交给动效代码）。
    """
    missing: list[str] = []

    def substitute(match: "re.Match[str]") -> str:
        key = match.group(1)
        value = tokens.get(key)
        if value is None:
            missing.append(key)
            return match.group(0)
        return str(value)

    text = _PLACEHOLDER_RE.sub(substitute, QSS_TEMPLATE)
    if missing:
        raise TokenError("QSS 模板引用了不存在的令牌：" + "、".join(sorted(set(missing))))
    header = [
        "/* 主题：核心制度执行核查系统（浅色）",
        " * 本文件由 core_system_check.ui.theme 从 design-system/default/tokens.json 生成。",
        " * 请改令牌文件后重新生成，不要手改本文件。",
        " *",
        " * 动效：Qt QSS 无动画时长属性，动效时长走 duration 令牌，由动效代码读取；",
        " * 降级开关等价于 prefers-reduced-motion —— reduce_motion=True 时 duration 令牌归零。",
        " * 数值列 tabular-nums：QSS 无该属性，用等宽字体 + OpenType tnum 特性实现，",
        " * 见 core_system_check.ui.theme.apply_tabular_nums。",
        " * 分层：QSS 不支持 box-shadow，层级靠 hairline 描边 + 背景色差表达。",
        " */",
    ]
    if reduce_motion:
        header.append(" * reduce-motion: on（四档动效时长已归零）")
    return "\n".join(header) + "\n\n" + text


def motion_scale(tokens: Tokens, reduce_motion: bool = False) -> Dict[str, int]:
    """返回动效时长令牌（毫秒）。降级开关打开时全部归零。"""
    scale: Dict[str, int] = {}
    for key in ("duration.1", "duration.2", "duration.3", "duration.4"):
        value = tokens.get(key)
        if value is None:
            raise TokenError(f"令牌缺失：{key}")
        scale[key.split(".")[-1]] = 0 if reduce_motion else int(value)
    return scale


# ---------------------------------------------------------------------------
# 减弱动效开关（prefers-reduced-motion 的 Qt 等价物，任务 51 步骤 3）
# ---------------------------------------------------------------------------

# QSS 没有动画时长属性，动效时长由动效代码经 :func:`motion_scale` 读取；
# 本开关置位后四档时长归零，**状态变化本身保留**（不靠动效表达「变了」）。
_REDUCE_MOTION = False


def set_reduce_motion(on: bool) -> None:
    """置减弱动效开关（界面菜单「设置 → 减弱动效」消费）。"""
    global _REDUCE_MOTION
    _REDUCE_MOTION = bool(on)


def reduce_motion_enabled() -> bool:
    """当前减弱动效开关状态。"""
    return _REDUCE_MOTION


def current_motion_scale() -> Dict[str, int]:
    """当前生效的动效时长（毫秒）：开关打开时全部归零（动效代码消费）。"""
    return motion_scale(load_tokens(), reduce_motion=_REDUCE_MOTION)


def write_qss(path: Optional[pathlib.Path] = None, reduce_motion: bool = False) -> pathlib.Path:
    """生成并落盘 theme.qss。"""
    qss_path = pathlib.Path(path) if path else DEFAULT_QSS_PATH
    qss_path.parent.mkdir(parents=True, exist_ok=True)
    qss_path.write_text(render_qss(load_tokens(), reduce_motion=reduce_motion), encoding="utf-8")
    return qss_path


def render_tokens_css(tokens: Tokens) -> str:
    """把令牌导出成 CSS 自定义属性（文档与 Web 侧用，与 theme.qss 同源）。"""
    lines = [
        "/* 设计令牌（CSS 侧导出）—— 由 core_system_check.ui.theme 从 tokens.json 生成。",
        " * 改令牌请改 design-system/default/tokens.json，然后重新生成。",
        " */",
        ":root {",
    ]
    for key, value in tokens.as_dict().items():
        if key.startswith("meta."):
            continue
        lines.append(f"  --{key.replace('.', '-')}: {value};")
    lines.append("}")
    return "\n".join(lines) + "\n"


def write_tokens_css(path: Optional[pathlib.Path] = None) -> pathlib.Path:
    """生成并落盘 tokens.css（与 theme.qss 同源）。"""
    css_path = pathlib.Path(path) if path else DEFAULT_TOKENS_PATH.parent / "tokens.css"
    css_path.parent.mkdir(parents=True, exist_ok=True)
    css_path.write_text(render_tokens_css(load_tokens()), encoding="utf-8")
    return css_path


def check_qss(path: Optional[pathlib.Path] = None) -> bool:
    """校验已落盘的 theme.qss 与当前令牌一致（CI 用）。"""
    qss_path = pathlib.Path(path) if path else DEFAULT_QSS_PATH
    if not qss_path.exists():
        return False
    return qss_path.read_text(encoding="utf-8") == render_qss(load_tokens())


def apply_theme(app: Any, tokens: Optional[Tokens] = None, reduce_motion: bool = False) -> str:
    """把主题装到 ``QApplication`` 上，返回落地的样式表文本。"""
    tokens = tokens or load_tokens()
    style = render_qss(tokens, reduce_motion=reduce_motion)
    app.setStyleSheet(style)
    return style


def apply_tabular_nums(font: Any) -> Any:
    """给字体打开 OpenType ``tnum`` 特性，让数值列字宽一致（tabular-nums 等价）。"""
    try:
        font.setFeature("tnum", 1)
    except Exception:  # pragma: no cover - 平台字体不支持时退到等宽字体方案
        pass
    return font


def icons_dir() -> pathlib.Path:
    """图标目录（Lucide 风格线性 SVG，按尺寸分 12 / 16 两档）。"""
    return ICONS_DIR


def icon_path(name: str, size: int = 16) -> pathlib.Path:
    """定位图标文件。优先取尺寸分档目录，其次取图标根目录。"""
    tier = icons_dir() / str(size) / f"{name}.svg"
    if tier.exists():
        return tier
    return icons_dir() / f"{name}.svg"


def icon_svg_bytes(
    name: str,
    color: Optional[str] = None,
    tokens: Optional[Tokens] = None,
    size: int = 16,
) -> bytes:
    """读图标 SVG 并把占位描边色替换成令牌色值。"""
    path = icon_path(name, size)
    if not path.exists():
        raise FileNotFoundError(f"找不到图标：{path}")
    text = path.read_text(encoding="utf-8")
    if color is None:
        tokens = tokens or load_tokens()
        color = tokens.get("color.text")
        if not color:
            raise TokenError("令牌缺失：color.text")
    text = text.replace(f'stroke="{_SVG_STROKE_TOKEN}"', f'stroke="{color}"')
    return text.encode("utf-8")


def icon_pixmap(name: str, size: int = 16, color: Optional[str] = None, ratio: float = 1.0):
    """把 SVG 渲染成 QPixmap（图标不得用 emoji、不得用 PNG 缩放）。"""
    from PySide6.QtCore import QByteArray, Qt
    from PySide6.QtGui import QPainter, QPixmap
    from PySide6.QtSvg import QSvgRenderer

    renderer = QSvgRenderer(QByteArray(icon_svg_bytes(name, color=color, size=size)))
    pixmap = QPixmap(int(size * ratio), int(size * ratio))
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    return pixmap


QSS_TEMPLATE = """
/* ===== 1. 基础层 ===== */
QWidget {
    background-color: {{color.background}};
    color: {{color.text}};
    font-family: {{font.sans}};
    font-size: {{font.size-base}};
}

QMainWindow, QDialog {
    background-color: {{color.background}};
}

QFrame[role="panel"] {
    background-color: {{color.surface}};
    border: {{size.hairline}} solid {{color.border}};
    border-radius: {{radius.md}};
}

QWidget[role="card"] {
    background-color: {{color.surface}};
    border: {{size.hairline}} solid {{color.border}};
    border-radius: {{radius.lg}};
}

/* ===== 2. 文本层级 ===== */
QLabel[variant="pageTitle"] {
    font-size: {{font.size-xl}};
    font-weight: {{font.weight-semibold}};
    color: {{color.text}};
}

QLabel[variant="sectionTitle"] {
    font-size: {{font.size-lg}};
    font-weight: {{font.weight-medium}};
    color: {{color.text}};
}

QLabel[variant="metric"] {
    font-size: {{font.size-3xl}};
    font-weight: {{font.weight-semibold}};
    color: {{color.text}};
}

QLabel[variant="muted"] {
    font-size: {{font.size-xs}};
    color: {{color.text-muted}};
}

QLabel[variant="caption"] {
    font-size: {{font.size-2xs}};
    color: {{color.text-muted}};
}

QLabel[variant="mono"] {
    font-family: {{font.mono}};
    font-size: {{font.size-sm}};
    color: {{color.text}};
}

/* ===== 3. 状态徽标（颜色 + 文字双重编码，不靠颜色单独承载含义） ===== */
QLabel[badge="pass"] {
    background-color: {{color.pass-bg}};
    color: {{color.pass}};
    border: {{size.hairline}} solid {{color.pass}};
    border-radius: {{radius.pill}};
    padding: {{space.1}} {{space.3}};
    font-size: {{font.size-xs}};
    font-weight: {{font.weight-medium}};
}

QLabel[badge="fail"] {
    background-color: {{color.fail-bg}};
    color: {{color.fail}};
    border: {{size.hairline}} solid {{color.fail}};
    border-radius: {{radius.pill}};
    padding: {{space.1}} {{space.3}};
    font-size: {{font.size-xs}};
    font-weight: {{font.weight-medium}};
}

QLabel[badge="manual"] {
    background-color: {{color.manual-bg}};
    color: {{color.manual}};
    border: {{size.hairline}} solid {{color.manual}};
    border-radius: {{radius.pill}};
    padding: {{space.1}} {{space.3}};
    font-size: {{font.size-xs}};
    font-weight: {{font.weight-medium}};
}

QLabel[badge="info"] {
    background-color: {{color.info-bg}};
    color: {{color.info}};
    border: {{size.hairline}} solid {{color.info}};
    border-radius: {{radius.pill}};
    padding: {{space.1}} {{space.3}};
    font-size: {{font.size-xs}};
    font-weight: {{font.weight-medium}};
}

/* ===== 4. 按钮 ===== */
QPushButton {
    background-color: {{color.surface}};
    color: {{color.text}};
    border: {{size.hairline}} solid {{color.border-strong}};
    border-radius: {{radius.md}};
    padding: {{space.2}} {{space.4}};
    min-height: {{size.control-sm}};
    font-size: {{font.size-base}};
}

QPushButton:hover {
    background-color: {{color.hover}};
    border-color: {{color.primary}};
}

QPushButton:pressed {
    background-color: {{color.track}};
    border-color: {{color.primary-pressed}};
    padding-top: {{space.3}};
    padding-bottom: {{space.1}};
}

QPushButton:focus {
    border: {{size.focus-ring-width}} solid {{color.ring}};
}

QPushButton:disabled {
    color: {{color.text-placeholder}};
    background-color: {{color.surface-muted}};
    border-color: {{color.border}};
}

QPushButton[variant="primary"] {
    background-color: {{color.primary}};
    color: {{color.on-primary}};
    border-color: {{color.primary}};
    font-weight: {{font.weight-medium}};
}

QPushButton[variant="primary"]:hover {
    background-color: {{color.primary-hover}};
    border-color: {{color.primary-hover}};
}

QPushButton[variant="primary"]:pressed {
    background-color: {{color.primary-pressed}};
    border-color: {{color.primary-pressed}};
}

QPushButton[variant="primary"]:focus {
    border: {{size.focus-ring-width}} solid {{color.ring}};
}

QPushButton[variant="primary"]:disabled {
    background-color: {{color.track}};
    color: {{color.text-placeholder}};
    border-color: {{color.border}};
}

QPushButton[variant="danger"] {
    background-color: {{color.surface}};
    color: {{color.fail}};
    border-color: {{color.fail}};
}

QPushButton[variant="danger"]:hover {
    background-color: {{color.fail-bg}};
}

QPushButton[variant="danger"]:focus {
    border: {{size.focus-ring-width}} solid {{color.ring}};
}

/* ===== 5. 输入控件 ===== */
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox {
    background-color: {{color.surface}};
    color: {{color.text}};
    border: {{size.hairline}} solid {{color.border-strong}};
    border-radius: {{radius.sm}};
    padding: {{space.2}} {{space.3}};
    min-height: {{size.control-sm}};
    selection-background-color: {{color.selected}};
    selection-color: {{color.text}};
}

QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus {
    border: {{size.focus-ring-width}} solid {{color.ring}};
}

QLineEdit:disabled, QTextEdit:disabled {
    background-color: {{color.surface-muted}};
    color: {{color.text-placeholder}};
    border-color: {{color.border}};
}

QLineEdit[invalid="true"] {
    border: {{size.focus-ring-width}} solid {{color.fail}};
    background-color: {{color.fail-bg}};
}

QLineEdit::placeholder, QTextEdit::placeholder {
    color: {{color.text-placeholder}};
}

QComboBox {
    background-color: {{color.surface}};
    color: {{color.text}};
    border: {{size.hairline}} solid {{color.border-strong}};
    border-radius: {{radius.sm}};
    padding: {{space.2}} {{space.3}};
    min-height: {{size.control-sm}};
}

QComboBox:hover {
    border-color: {{color.primary}};
}

QComboBox:focus {
    border: {{size.focus-ring-width}} solid {{color.ring}};
}

QComboBox:disabled {
    color: {{color.text-placeholder}};
    background-color: {{color.surface-muted}};
}

QComboBox::drop-down {
    width: {{size.icon-lg}};
    border-left: {{size.hairline}} solid {{color.border}};
}

QComboBox QAbstractItemView {
    background-color: {{color.surface}};
    border: {{size.hairline}} solid {{color.border-strong}};
    selection-background-color: {{color.selected}};
    selection-color: {{color.text}};
    outline: none;
}

QCheckBox, QRadioButton {
    color: {{color.text}};
    spacing: {{space.2}};
    background: transparent;
}

QCheckBox:focus, QRadioButton:focus {
    color: {{color.primary}};
}

QCheckBox::indicator, QRadioButton::indicator {
    width: {{size.icon}};
    height: {{size.icon}};
    border: {{size.hairline}} solid {{color.border-strong}};
    border-radius: {{radius.sm}};
    background-color: {{color.surface}};
}

QCheckBox::indicator:checked {
    background-color: {{color.primary}};
    border-color: {{color.primary}};
}

QCheckBox::indicator:disabled {
    background-color: {{color.surface-muted}};
    border-color: {{color.border}};
}

/* ===== 6. 表格（核查类产品的主界面） ===== */
QTableView {
    background-color: {{color.surface}};
    alternate-background-color: {{color.surface-muted}};
    color: {{color.text}};
    border: {{size.hairline}} solid {{color.border}};
    border-radius: {{radius.md}};
    gridline-color: {{color.border}};
    selection-background-color: {{color.selected}};
    selection-color: {{color.text}};
    font-size: {{font.size-sm}};
    outline: none;
}

QTableView::item {
    padding: {{space.1}} {{space.2}};
    border-bottom: {{size.hairline}} solid {{color.border}};
}

QTableView::item:hover {
    background-color: {{color.hover}};
}

QTableView::item:selected {
    background-color: {{color.selected}};
    color: {{color.text}};
}

QTableView:focus {
    border: {{size.focus-ring-width}} solid {{color.ring}};
}

QHeaderView {
    background-color: {{color.surface-muted}};
    border: none;
}

QHeaderView::section {
    background-color: {{color.surface-muted}};
    color: {{color.text-muted}};
    border: none;
    border-bottom: {{size.hairline}} solid {{color.border-strong}};
    border-right: {{size.hairline}} solid {{color.border}};
    padding: {{space.2}} {{space.3}};
    min-height: {{size.header}};
    font-size: {{font.size-xs}};
    font-weight: {{font.weight-semibold}};
}

QHeaderView::section:hover {
    background-color: {{color.hover}};
    color: {{color.text}};
}

QHeaderView::section:first {
    border-left: none;
}

QTableCornerButton::section {
    background-color: {{color.surface-muted}};
    border: none;
}

/* ===== 7. 树与列表 ===== */
QTreeView, QTreeWidget, QListView, QListWidget {
    background-color: {{color.surface}};
    color: {{color.text}};
    border: {{size.hairline}} solid {{color.border}};
    border-radius: {{radius.md}};
    outline: none;
}

QTreeView::item, QTreeWidget::item, QListView::item, QListWidget::item {
    padding: {{space.1}} {{space.2}};
    border-radius: {{radius.sm}};
}

QTreeView::item:hover, QTreeWidget::item:hover, QListView::item:hover, QListWidget::item:hover {
    background-color: {{color.hover}};
}

QTreeView::item:selected, QTreeWidget::item:selected, QListView::item:selected, QListWidget::item:selected {
    background-color: {{color.selected}};
    color: {{color.text}};
}

QTreeView:focus, QListView:focus {
    border: {{size.focus-ring-width}} solid {{color.ring}};
}

/* ===== 8. 菜单与标签页 ===== */
QMenu {
    background-color: {{color.surface}};
    color: {{color.text}};
    border: {{size.hairline}} solid {{color.border-strong}};
    border-radius: {{radius.md}};
    padding: {{space.1}};
}

QMenu::item {
    padding: {{space.2}} {{space.4}};
    border-radius: {{radius.sm}};
}

QMenu::item:selected {
    background-color: {{color.selected}};
    color: {{color.text}};
}

QMenu::item:disabled {
    color: {{color.text-placeholder}};
}

QMenu::separator {
    height: {{size.hairline}};
    background-color: {{color.border}};
    margin: {{space.1}} {{space.2}};
}

QTabWidget::pane {
    border: {{size.hairline}} solid {{color.border}};
    border-radius: {{radius.md}};
    background-color: {{color.surface}};
}

QTabBar {
    qproperty-drawBase: 0;
    background-color: {{color.background}};
}

QTabBar::tab {
    background-color: transparent;
    color: {{color.text-muted}};
    border: {{size.hairline}} solid transparent;
    border-bottom: {{size.hairline}} solid {{color.border}};
    padding: {{space.2}} {{space.4}};
    min-height: {{size.control-md}};
}

QTabBar::tab:hover {
    color: {{color.text}};
    background-color: {{color.hover}};
}

QTabBar::tab:selected {
    color: {{color.primary}};
    border-bottom: {{size.focus-ring-width}} solid {{color.primary}};
    font-weight: {{font.weight-medium}};
}

QTabBar::tab:focus {
    border: {{size.focus-ring-width}} solid {{color.ring}};
    border-bottom: {{size.focus-ring-width}} solid {{color.primary}};
}

/* ===== 9. 进度与状态栏 ===== */
QProgressBar {
    background-color: {{color.track}};
    border: none;
    border-radius: {{radius.pill}};
    height: {{size.control-sm}};
    text-align: center;
    color: {{color.text-muted}};
    font-size: {{font.size-xs}};
}

QProgressBar::chunk {
    background-color: {{color.primary}};
    border-radius: {{radius.pill}};
}

QStatusBar {
    background-color: {{color.surface-muted}};
    color: {{color.text-muted}};
    border-top: {{size.hairline}} solid {{color.border}};
}

QStatusBar::item {
    border: none;
}

/* ===== 10. 提示与对话框 ===== */
QToolTip {
    background-color: {{color.text}};
    color: {{color.text-inverse}};
    border: none;
    border-radius: {{radius.sm}};
    padding: {{space.2}} {{space.3}};
    font-size: {{font.size-xs}};
}

QDialog {
    background-color: {{color.surface}};
    border: {{size.hairline}} solid {{color.border-strong}};
    border-radius: {{radius.lg}};
}

QDialog QLabel {
    color: {{color.text}};
}

QGroupBox {
    border: {{size.hairline}} solid {{color.border}};
    border-radius: {{radius.md}};
    margin-top: {{space.4}};
    padding-top: {{space.3}};
    color: {{color.text-muted}};
    font-size: {{font.size-xs}};
}

QGroupBox::title {
    subcontrol-origin: margin;
    left: {{space.3}};
    padding: 0 {{space.2}};
    color: {{color.text-muted}};
}

/* ===== 11. 滚动条 ===== */
QScrollBar:vertical {
    background-color: {{color.background}};
    width: {{size.control-sm}};
    margin: 0;
}

QScrollBar::handle:vertical {
    background-color: {{color.border-strong}};
    border-radius: {{radius.sm}};
    min-height: {{size.row}};
}

QScrollBar::handle:vertical:hover {
    background-color: {{color.text-placeholder}};
}

QScrollBar:horizontal {
    background-color: {{color.background}};
    height: {{size.control-sm}};
    margin: 0;
}

QScrollBar::handle:horizontal {
    background-color: {{color.border-strong}};
    border-radius: {{radius.sm}};
    min-width: {{size.row}};
}

QScrollBar::add-line, QScrollBar::sub-line {
    height: 0;
    width: 0;
    background: none;
    border: none;
}

QScrollBar::add-page, QScrollBar::sub-page {
    background: none;
}

/* ===== 12. 分隔条与分割线 ===== */
QSplitter::handle {
    background-color: {{color.border}};
}

QSplitter::handle:horizontal {
    width: {{size.hairline}};
}

QSplitter::handle:vertical {
    height: {{size.hairline}};
}

QScrollArea {
    border: none;
    background-color: {{color.background}};
}
"""


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m core_system_check.ui.theme",
        description="从设计令牌生成 theme.qss",
    )
    parser.add_argument("--out", default=None, help="输出路径（缺省 src/core_system_check/ui/theme.qss）")
    parser.add_argument("--tokens-css", default=None, help="同时导出 CSS 侧令牌到指定路径")
    parser.add_argument("--check", action="store_true", help="只校验已落盘的 theme.qss 是否与令牌同步")
    parser.add_argument("--print", dest="dump", action="store_true", help="打印样式表到标准输出")
    parser.add_argument("--reduce-motion", action="store_true", help="按降级开关渲染（动效时长归零）")
    args = parser.parse_args(argv)

    if args.check:
        ok = check_qss(pathlib.Path(args.out) if args.out else None)
        print("theme.qss 与令牌一致" if ok else "theme.qss 与令牌不一致，请重新生成")
        return 0 if ok else 1
    if args.dump:
        sys.stdout.write(render_qss(load_tokens(), reduce_motion=args.reduce_motion))
        return 0
    path = write_qss(
        pathlib.Path(args.out) if args.out else None,
        reduce_motion=args.reduce_motion,
    )
    print(f"已生成：{path}")
    if args.tokens_css:
        css_path = write_tokens_css(pathlib.Path(args.tokens_css))
        print(f"已生成：{css_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
