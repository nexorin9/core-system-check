# -*- coding: utf-8 -*-
"""底部趋势区（任务 4 骨架 + 任务 47 真实折线接线）。

QPainter 自绘条款达成率趋势（按批次期数），含坐标轴与刻度；
**不引第三方图表库**（plan.md §2「简化」：引图表库会让皮肤成为模板感来源）。
一张图只表达一个结论（UI_BASELINE §7）：标题写结论式文案，
如「CS-R01 达成率近 N 期走势」；选条款经下拉切换（任务 47 步骤 2）。

三态（任务 47 步骤 3）：

* 无批次 / 无数据 → 空态：下一步动作文案；
* 单批次（一期）→「至少两期才成趋势」提示 + 单点；
* 多批次 → 折线 + 坐标轴 + 刻度。

达成率口径：分母只计已判定（达标 + 不达标）；某期无已判定行 → 不画点
（不伪装成 0%）。颜色/字号全部走令牌，无裸色值、无 emoji。
"""

from __future__ import annotations

from typing import List, Optional, Sequence, Tuple

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from core_system_check.ui import theme
from core_system_check.ui.layout import font_families, px, tokens

#: 趋势点：(期间, 达成率 0..1 或 None=该期无已判定行)。
TrendPoint = Tuple[str, Optional[float]]


class TrendCanvas(QWidget):
    """自绘折线容器：坐标轴 + 刻度 + 折线 + 三态文案。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        # 高度交给布局比例（主窗口底部 stretch），只设令牌来源的最小高度
        self.setMinimumHeight(px("size.row-relaxed"))
        self._title = ""
        self._points: List[TrendPoint] = []
        self._hint = ""

    # -- 数据入口（测试断言点：data_points / chart_mode） --------------------

    def set_chart(self, title: str, points: Sequence[TrendPoint], hint: str = "") -> None:
        self._title = title
        self._points = list(points)
        self._hint = hint
        self.update()

    def data_points(self) -> List[TrendPoint]:
        return list(self._points)

    @property
    def chart_mode(self) -> str:
        """empty / single / multi（三态，任务 47 步骤 3）。"""
        decided = [rate for _period, rate in self._points if rate is not None]
        if not self._points:
            return "empty"
        if len(decided) <= 1:
            return "single"
        return "multi"

    def title_text(self) -> str:
        return self._title

    # -- 绘制 ----------------------------------------------------------------

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        tk = tokens()
        width = self.width()
        height = self.height()

        axis = QColor(tk["color.border-strong"])
        muted = QColor(tk["color.text-muted"])
        text_color = QColor(tk["color.text"])
        primary = QColor(tk["color.primary"])

        font = painter.font()
        font.setFamilies(font_families("font.sans"))
        font.setPixelSize(px("font.size-2xs"))

        # 标题（结论式文案，一张图只表达一个结论）
        painter.setFont(font)
        painter.setPen(text_color)
        title_font = painter.font()
        title_font.setPixelSize(px("font.size-sm"))
        # 字重走 font.weight-medium 令牌（中文不用 700 以上）
        title_font.setWeight(QFont.Weight(int(tk["font.weight-medium"])))
        painter.setFont(title_font)
        painter.drawText(px("space.2"), px("space.1"), width - px("space.4"), px("space.5"),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         self._title or "条款达成率趋势")
        painter.setFont(font)

        # 绘图区（轴线 1px hairline，UI_BASELINE §1 允许的裸值例外）
        origin_x = px("space.10")
        origin_y = height - px("space.6")
        plot_right = width - px("space.2")
        plot_top = px("space.8")
        painter.setPen(QPen(axis, 1))
        painter.drawLine(QPoint(origin_x, plot_top), QPoint(origin_x, origin_y))
        painter.drawLine(QPoint(origin_x, origin_y), QPoint(plot_right, origin_y))

        # Y 轴刻度：0% / 50% / 100%（达成率口径 0..1）
        painter.setPen(muted)
        for fraction in (0.0, 0.5, 1.0):
            y = int(round(origin_y - fraction * (origin_y - plot_top)))
            painter.drawText(
                0, y - px("space.2"), origin_x - px("space.1"), px("space.4"),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{fraction * 100:.0f}%",
            )
            if fraction > 0.0:
                painter.setPen(QPen(QColor(tk["color.border"]), 1))
                painter.drawLine(QPoint(origin_x, y), QPoint(plot_right, y))
                painter.setPen(muted)

        if self.chart_mode == "empty":
            # 空态：下一步动作文案（UI_BASELINE §7：图表必带空数据态）
            painter.setPen(muted)
            painter.drawText(
                self.rect().adjusted(0, px("space.6"), 0, 0),
                Qt.AlignmentFlag.AlignCenter,
                self._hint or "暂无趋势数据——先跑一个批次",
            )
            painter.end()
            return

        # 折线：期间升序；达成率 None 的点不画（不伪装成 0%）
        plotted: List[QPoint] = []
        n = len(self._points)
        span = max(1, n - 1)
        for i, (period, rate) in enumerate(self._points):
            x = int(round(origin_x + (i / span) * (plot_right - origin_x - px("space.4"))))
            if rate is not None:
                y = int(round(origin_y - rate * (origin_y - plot_top)))
                plotted.append(QPoint(x, y))
            # X 轴刻度：期间标签
            painter.setPen(muted)
            painter.drawText(
                x - px("space.6"), origin_y + px("space.1"), px("space.10"), px("space.4"),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                period,
            )

        if len(plotted) >= 2:
            painter.setPen(QPen(primary, 1))
            for a, b in zip(plotted, plotted[1:]):
                painter.drawLine(a, b)
        # 数据点（实心圆 + 主色描边）
        point_radius = px("space.1")
        for point in plotted:
            painter.setBrush(primary)
            painter.setPen(QPen(QColor(tk["color.surface"]), 1))
            painter.drawEllipse(point, point_radius, point_radius)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        if self.chart_mode == "single":
            painter.setPen(muted)
            painter.drawText(
                self.rect().adjusted(0, px("space.6"), 0, 0),
                Qt.AlignmentFlag.AlignCenter,
                self._hint or "至少两期才成趋势——当前仅一期数据",
            )
        painter.end()


class TrendPanel(QFrame):
    """趋势区面板：标题 + 条款下拉 + 自绘容器。"""

    #: 选条款切换趋势（任务 47 步骤 2）
    clause_selected = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setProperty("role", "panel")

        layout = QVBoxLayout(self)
        layout.setSpacing(px("space.2"))
        layout.setContentsMargins(px("space.3"), px("space.3"), px("space.3"), px("space.3"))

        header = QHBoxLayout()
        header.setSpacing(px("space.1"))
        icon_label = QLabel()
        icon_label.setPixmap(theme.icon_pixmap("trend-up", size=px("size.icon")))
        title = QLabel("趋势")
        title.setProperty("variant", "sectionTitle")
        caption = QLabel("一张图只表达一个结论（达成率分母只计已判定）")
        caption.setProperty("variant", "muted")
        header.addWidget(icon_label)
        header.addWidget(title)
        header.addWidget(caption)
        header.addStretch(1)
        # 选条款切换趋势（下拉；焦点可见 QSS 已覆盖 QComboBox:focus）
        self._combo = QComboBox()
        self._combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._combo.setToolTip("选择条款查看达成率趋势（按批次期数）")
        self._combo.currentIndexChanged.connect(self._on_clause_changed)
        header.addWidget(self._combo)
        layout.addLayout(header)

        self._canvas = TrendCanvas(self)
        layout.addWidget(self._canvas, 1)
        self.show_empty()

    def _on_clause_changed(self, _index: int) -> None:
        clause = self.current_clause()
        if clause:
            self.clause_selected.emit(clause)

    def set_clauses(self, codes: Sequence[str], selected: str = "") -> None:
        """填充条款下拉（有判定行的条款码；保持当前选择）。"""
        current = self._combo.currentData()
        self._combo.blockSignals(True)
        self._combo.clear()
        for code in codes:
            self._combo.addItem(code, code)
        if selected:
            index = self._combo.findData(selected)
            self._combo.setCurrentIndex(index if index >= 0 else 0)
        elif current is not None:
            index = self._combo.findData(current)
            if index >= 0:
                self._combo.setCurrentIndex(index)
        self._combo.blockSignals(False)

    def current_clause(self) -> str:
        data = self._combo.currentData()
        return str(data) if data else ""

    def show_chart(self, clause_code: str, points: Sequence[TrendPoint]) -> None:
        """渲染一个条款的趋势（标题结论式；三态文案由画布处理）。"""
        decided = [rate for _period, rate in points if rate is not None]
        if not points:
            title = f"{clause_code} 达成率趋势"
            hint = "暂无趋势数据——把导出放进投递目录 inbox/{病区}/{期间}/，或点『载入示例批次』"
        elif len(decided) <= 1:
            title = f"{clause_code} 达成率（近 {len(points)} 期）"
            hint = "至少两期才成趋势——当前仅一期已判定数据"
        else:
            title = f"{clause_code} 达成率近 {len(decided)} 期走势"
            hint = ""
        self._canvas.set_chart(title, points, hint=hint)

    def show_empty(self) -> None:
        """空态：容器维持轴线占位与空数据文案（折线随数据接入）。"""
        self._canvas.set_chart(
            "条款达成率趋势",
            [],
            hint="暂无趋势数据——把导出放进投递目录 inbox/{病区}/{期间}/，或点『载入示例批次』",
        )

    def canvas(self) -> TrendCanvas:
        return self._canvas

    def clause_combo(self) -> QComboBox:
        return self._combo
