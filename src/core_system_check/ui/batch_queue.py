# -*- coding: utf-8 -*-
"""左侧批次队列面板（任务 4 骨架 + 任务 13 真实数据接线）。

固定宽 240px（``size.sidebar`` 令牌，docs/DESIGN.md §5），列出历史批次：
病区 / 期间 / 状态（6 态中文）/ 达成率 / 待人工数。状态徽标走语义四色
（:data:`core_system_check.ui.workbench.STATE_BADGE_TOKENS`，颜色读自
``theme.load_tokens()``，**界面代码无裸色值**）；图标用现有 SVG
（pass/fail/manual/info），禁 emoji。

样式纪律：面板/文字/列表全部走 ``theme.qss``（QSS 已覆盖 QListWidget 与
``[role="panel"]`` / ``[variant=...]``）；代码里只有令牌取值，无裸色值、
裸字号、裸间距（UI_BASELINE §1）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from core_system_check.ui import theme
from core_system_check.ui.layout import px, tokens
from core_system_check.ui.verdict_table import BADGE_TOKEN_KEYS
from core_system_check.ui.workbench import STATE_BADGE_TOKENS

#: 空态文案具体到下一步动作（任务 13 步骤 1 / docs/DESIGN.md §4 七态矩阵）。
EMPTY_QUEUE_TEXT = (
    "0 个批次——把导出放进投递目录 inbox/{病区}/{期间}/，"
    "或点『从 EMR 取数』，或点『载入示例批次』"
)


@dataclass(frozen=True)
class BatchQueueItem:
    """批次队列条目（骨架占位对象，不是业务实体）。"""

    batch_ref: str
    ward_code: str
    period: str
    state: str

    @property
    def display_text(self) -> str:
        return f"{self.ward_code} · {self.period} · {self.state}"


@dataclass(frozen=True)
class RealBatchItem:
    """真实批次条目（任务 13 步骤 1：store batches 表 + 判定行实算）。

    ``badge`` 是语义四态之一（pass/fail/manual/info），由
    :data:`STATE_BADGE_TOKENS` 从批次 6 态映射；``rate_text`` /
    ``pending_manual`` 来自当前批次判定行（达成率分母只计已判定）。
    """

    batch_ref: str
    ward_code: str
    period: str
    state: str
    badge: str
    rate_text: str
    pending_manual: int
    total_rows: int = 0
    degraded: bool = False
    partial_failure: bool = False
    pending_writeback: bool = False

    @property
    def display_text(self) -> str:
        marks: List[str] = []
        if self.degraded:
            marks.append("降级批")
        if self.pending_writeback:
            marks.append("待写回")
        if self.partial_failure:
            marks.append("部分失败")
        suffix = ("｜" + "·".join(marks)) if marks else ""
        return (
            f"{self.ward_code} · {self.period}\n"
            f"{self.state} · 达成 {self.rate_text} · 待人工 {self.pending_manual}{suffix}"
        )

    @property
    def tooltip(self) -> str:
        return (
            f"批次 {self.batch_ref[:12]}…\n"
            f"病区 {self.ward_code}｜期间 {self.period}｜状态 {self.state}\n"
            f"判定行 {self.total_rows}｜达成率 {self.rate_text}（分母只计已判定）｜"
            f"待人工 {self.pending_manual}"
            + ("\n降级批：语义通道未配置，CS-R14 全待人工，不写回" if self.degraded else "")
            + ("\n待写回：台账侧失败，重放走待写回队列" if self.pending_writeback else "")
        )


def state_icon_name(badge: str) -> str:
    """语义四态 → 现有 SVG 图标名（pass/fail/manual/info；禁 emoji）。"""
    return badge if badge in ("pass", "fail", "manual", "info") else "batch"


def state_badge_icon(badge: str) -> QIcon:
    """状态徽标图标：SVG 线性图标描边染语义令牌色（颜色读自 tokens，无裸色值）。"""
    keys = BADGE_TOKEN_KEYS.get(badge)
    color = tokens()[keys[0]] if keys else tokens()["color.text-muted"]
    return QIcon(theme.icon_pixmap(state_icon_name(badge), size=px("size.icon"), color=color))


class BatchQueuePanel(QFrame):
    """批次队列：标题 + 说明 + 批次列表 + 计数 + 载入示例批次动作。

    信号（任务 13 接线）：

    * ``batch_selected(batch_ref)`` —— 选中批次变化（判定表与顶部数值即时切换）；
    * ``sample_load_requested()`` —— 点「载入示例批次」（首启引导 / 空态动作）。
    """

    batch_selected = Signal(str)
    sample_load_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setProperty("role", "panel")
        self.setFixedWidth(px("size.sidebar"))

        layout = QVBoxLayout(self)
        layout.setSpacing(px("space.2"))
        layout.setContentsMargins(px("space.3"), px("space.3"), px("space.3"), px("space.3"))

        header = QHBoxLayout()
        header.setSpacing(px("space.1"))
        icon_label = QLabel()
        icon_label.setPixmap(theme.icon_pixmap("batch", size=px("size.icon")))
        title = QLabel("批次队列")
        title.setProperty("variant", "sectionTitle")
        header.addWidget(icon_label)
        header.addWidget(title)
        header.addStretch(1)
        layout.addLayout(header)

        caption = QLabel("历史批次按月归档，点击切换批次")
        caption.setProperty("variant", "muted")
        caption.setWordWrap(True)
        layout.addWidget(caption)

        self._list = QListWidget()
        # 焦点可见：QSS 已覆盖 QListView/QListWidget 的 :focus 焦点环
        self._list.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._list.currentRowChanged.connect(self._on_current_row_changed)
        layout.addWidget(self._list, 1)

        # 首屏有数据的真实工作台：载入示例批次（对标商业项目，不能只有空壳）
        self._sample_button = QPushButton("载入示例批次")
        self._sample_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._sample_button.setToolTip(
            "对 tests/samples 种子数据跑 read_records + run_records + 落库，"
            "打开即见满数据判定表"
        )
        self._sample_button.clicked.connect(self.sample_load_requested.emit)
        layout.addWidget(self._sample_button)

        self._count_label = QLabel("0 个批次")
        self._count_label.setProperty("variant", "caption")
        self._count_label.setWordWrap(True)
        layout.addWidget(self._count_label)

    # -- 状态切换（七态里的空态落点之一） ----------------------------------

    def set_items(self, items: Sequence[BatchQueueItem]) -> None:
        """填充批次条目（骨架阶段喂占位数据）。"""
        self._list.clear()
        icon = QIcon(theme.icon_pixmap("batch", size=px("size.icon")))
        for item in items:
            row = QListWidgetItem(icon, item.display_text)
            row.setData(Qt.ItemDataRole.UserRole, item.batch_ref)
            row.setToolTip(f"{item.period}｜{item.ward_code}｜{item.state}")
            self._list.addItem(row)
        self._count_label.setText(f"{len(items)} 个批次")

    def set_real_items(self, items: Sequence[RealBatchItem]) -> None:
        """填充真实批次条目（任务 13 步骤 1：状态徽标走语义四色）。"""
        self._list.clear()
        for item in items:
            row = QListWidgetItem(state_badge_icon(item.badge), item.display_text)
            row.setData(Qt.ItemDataRole.UserRole, item.batch_ref)
            row.setToolTip(item.tooltip)
            self._list.addItem(row)
        self._count_label.setText(f"{len(items)} 个批次" if items else EMPTY_QUEUE_TEXT)

    def show_empty(self) -> None:
        """队列空态：列表清空，计数说明下一步动作（投递目录 / 从 EMR 取数）。"""
        self._list.clear()
        self._count_label.setText(EMPTY_QUEUE_TEXT)

    def selected_batch_ref(self) -> str:
        """当前选中条目的批次引用（无选中返回空串）。"""
        row = self._list.currentItem()
        if row is None:
            return ""
        value = row.data(Qt.ItemDataRole.UserRole)
        return str(value) if value else ""

    def select_batch(self, batch_ref: str) -> None:
        """按 batch_ref 选中（刷新后保持选中；找不到则不动）。"""
        for index in range(self._list.count()):
            row = self._list.item(index)
            if row.data(Qt.ItemDataRole.UserRole) == batch_ref:
                self._list.setCurrentRow(index)
                return

    def _on_current_row_changed(self, _row: int) -> None:
        ref = self.selected_batch_ref()
        if ref:
            self.batch_selected.emit(ref)

    def list_widget(self) -> QListWidget:
        return self._list

    def sample_button(self) -> QPushButton:
        return self._sample_button


def skeleton_batch_items() -> List[BatchQueueItem]:
    """骨架占位批次（非真实批次号——脱敏占位纪律，spec §2 验收故事）。"""
    return [
        BatchQueueItem("<EXAMPLE_BATCH_01>", "WARD01", "2026-03", "待科室确认"),
        BatchQueueItem("<EXAMPLE_BATCH_02>", "WARD02", "2026-03", "已提交"),
        BatchQueueItem("<EXAMPLE_BATCH_03>", "WARD01", "2026-02", "已闭环"),
    ]