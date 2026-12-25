# -*- coding: utf-8 -*-
"""中部逐条款判定表（任务 4 骨架 + 任务 13/50 真实判定行接线）。

实现纪律（``uis/UI_BASELINE.md`` §8.3 + ``docs/DESIGN.md`` §1/§5）：

* ``QTableView`` + ``QAbstractTableModel``——不用 ``QTableWidget`` 逐格塞数据；
* **真实模式消费 :class:`~core_system_check.reporting.ledger.VerdictLedger`**：
  列序 / 表头 / 单元格文本 / 对齐 / 字体令牌 / 徽标规格全部经
  ``ledger.qt_value(row, col, role)`` 查询（任务 13 步骤 2），界面侧只做
  令牌名 → Qt 角色（QColor / QFont / Qt.AlignmentFlag）的映射，**无裸色值**；
* 结论徽标列：:class:`BadgeDelegate` 渲染「浅底深字 + 左边框 2px + SVG 图标」
  三重编码（:class:`~core_system_check.reporting.ledger.BadgeSpec`，颜色经
  ``theme.load_tokens()`` 取值）；
* 拒判行（``clause_code=""``）如实呈现：条款号显示「（拒判）」、结论待人工、
  工具提示给冲突原因（任务 13 步骤 2），**不隐藏**；
* 行高 32px（``size.row-compact``）、表头 40px（``size.header``，QSS
  ``QHeaderView::section`` 的 min-height 已覆盖）、粘性表头（QTableView 的
  表头本就不随内容滚动）；
* 数值列右对齐 + 等宽 + ``tnum``（``theme.apply_tabular_nums``）；
* 超过 200 行分页，每页 100（``page_size``，分页控件随数据量显隐）；
* 确认状态列（任务 50 步骤 1）：逐行确认 / 撤回后「已确认 / 未确认 / 快照失效」
  如实呈现，确认动作走 ``workflow/confirm.py``（界面不绕过确认直接写回）。

骨架模式（:class:`VerdictViewRow` 占位行）保留给 ``tests/test_ui_skeleton.py``
的既有断言；真实模式由 :meth:`VerdictTablePanel.show_ledger` 进入。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Sequence

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QRect,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QStyledItemDelegate,
    QStyle,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from core_system_check.reporting.ledger import LEDGER_COLUMNS, VerdictLedger
from core_system_check.ui import theme
from core_system_check.ui.layout import mono_font, px, tokens
from core_system_check.ui.workbench import CONFIRM_STATE_LABELS

# ---------------------------------------------------------------------------
# 列定义与视图行对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ColumnSpec:
    """一列的展示参数：字段名 / 表头 / 是否等宽 / 是否右对齐。"""

    field: str
    header: str
    mono: bool = False
    right_aligned: bool = False


# docs/DESIGN.md §1：条款号等宽、证据行右对齐等宽、数值右对齐。
VERDICT_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec("clause_code", "条款号", mono=True),
    ColumnSpec("badge_text", "结论"),
    ColumnSpec("basis_summary", "依据条文摘要"),
    ColumnSpec("evidence_lines", "证据行", mono=True, right_aligned=True),
    ColumnSpec("fixability", "可否自动整改"),
    ColumnSpec("decision_path", "判定路径", mono=True),
)

#: 真实模式追加在 VerdictLedger 列之后的确认状态列（任务 50 步骤 1）。
CONFIRM_COLUMN_HEADER = "确认状态"

# 结论四态 → 语义令牌（颜色不单独承载含义：徽标列同时给「文字 + 浅底深字」，
# docs/DESIGN.md §2。真实模式的徽标渲染走 BadgeSpec + BadgeDelegate）。
BADGE_TOKEN_KEYS = {
    "pass": ("color.pass", "color.pass-bg"),
    "fail": ("color.fail", "color.fail-bg"),
    "manual": ("color.manual", "color.manual-bg"),
    "info": ("color.info", "color.info-bg"),
}

# 可否自动整改三态的中文展示（catalog.FIXABILITY_STATES：auto/manual/exempt）。
FIXABILITY_LABELS = {"auto": "可自动整改", "manual": "需人工", "exempt": "本期豁免"}


@dataclass(frozen=True)
class VerdictViewRow:
    """判定表的视图行（骨架占位；不是 engine.verdicts.VerdictRow）。"""

    clause_code: str
    badge: str  # pass / fail / manual / info
    badge_text: str  # 达标 / 不达标 / 待人工 / 提示
    basis_summary: str
    evidence_lines: str  # "118;119"（源文件行号，等宽右对齐）
    fixability: str  # auto / manual / exempt
    decision_path: str  # "解析 → 实体绑定 → 规则"


def skeleton_verdict_rows() -> List[VerdictViewRow]:
    """骨架占位判定行（非业务结论；条款码与依据口径对齐 catalog.yaml）。"""
    return [
        VerdictViewRow("CS-R01", "pass", "达标", "工作日每天至少查房2次", "118;119", "auto", "解析 → 实体绑定 → 规则"),
        VerdictViewRow("CS-R02", "fail", "不达标", "非工作日至少查房1次", "126", "auto", "解析 → 实体绑定 → 规则"),
        VerdictViewRow("CS-R03", "manual", "待人工", "最高级别医师每周查房≥2次（级别口径未登记）", "—", "manual", "解析 → 实体绑定 → 规则 → 语义"),
        VerdictViewRow("CS-R09", "manual", "待人工", "抢救记录6小时内入病历（缺分钟精度）", "131", "manual", "解析 → 实体绑定 → 规则"),
        VerdictViewRow("CS-R14", "info", "提示", "这次记录算不算一次符合制度定义的行为（语义通道）", "140;141", "manual", "解析 → 实体绑定 → 规则 → 语义"),
        VerdictViewRow("CS-R17", "info", "提示", "缺陷严重程度分级：无全国统一口径，质控员手填", "—", "exempt", "解析 → 实体绑定"),
    ]


# ---------------------------------------------------------------------------
# 结论徽标委托（任务 13 步骤 2：浅底深字 + 左边框 + SVG 图标，无裸色值）
# ---------------------------------------------------------------------------


class BadgeDelegate(QStyledItemDelegate):
    """结论徽标单元格绘制：BadgeSpec 的令牌名 → QColor / QIcon。

    只接管「模型给出 BadgeSpec」的单元格（真实模式结论徽标列）；其余单元格
    回退默认绘制。颜色一律经 ``theme.load_tokens()`` 取值，**无裸色值**；
    图标用现有 SVG（``theme.icon_pixmap``），禁 emoji。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pixmap_cache: dict[tuple[str, str, int], QPixmap] = {}

    def _badge_pixmap(self, icon_name: str, color: str, size: int) -> QPixmap:
        key = (icon_name, color, size)
        pix = self._pixmap_cache.get(key)
        if pix is None:
            pix = theme.icon_pixmap(icon_name, size=size, color=color)
            self._pixmap_cache[key] = pix
        return pix

    def paint(self, painter, option, index) -> None:  # noqa: N802
        model = index.model()
        spec = getattr(model, "badge_spec_at", lambda _index: None)(index)
        if spec is None or not option.rect.isValid():
            super().paint(painter, option, index)
            return
        tk = tokens()
        rect = option.rect.adjusted(1, 1, -1, -1)  # 1px 内缩（UI_BASELINE 允许的 1px 例外）
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        # 浅底（-bg 令牌）
        painter.fillRect(rect, QColor(tk[spec.bg_token]))
        # 左边框 2px（BadgeSpec.border_width_px，边框令牌与前景同系）
        painter.fillRect(
            QRect(rect.left(), rect.top(), spec.border_width_px, rect.height()),
            QColor(tk[spec.border_token]),
        )
        # SVG 图标（描边染前景令牌色）+ 文字（前景令牌色）——三重编码，
        # 色盲用户靠图标与文字区分，不靠颜色单独承载（docs/DESIGN.md §2）。
        icon_size = px("size.icon")
        pixmap = self._badge_pixmap(spec.icon_name, tk[spec.fg_token], icon_size)
        text_rect = QRect(rect)
        if not pixmap.isNull():
            icon_x = rect.left() + spec.border_width_px + px("space.1")
            icon_y = rect.center().y() - icon_size // 2
            painter.drawPixmap(icon_x, icon_y, pixmap)
            text_rect.setLeft(icon_x + icon_size + px("space.1"))
        painter.setPen(QColor(tk[spec.fg_token]))
        painter.setFont(option.font)
        painter.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter,
            spec.text,
        )
        # 选中态补一圈主色描边（默认绘制被接管，选中可见性由这里保证）
        if option.state & QStyle.StateFlag.State_Selected:
            painter.setPen(QColor(tk["color.primary"]))
            painter.drawRect(rect)
        painter.restore()


# ---------------------------------------------------------------------------
# 表格模型
# ---------------------------------------------------------------------------


class VerdictTableModel(QAbstractTableModel):
    """判定表模型：真实模式（VerdictLedger）/ 骨架模式（占位行）/ 分页。

    * 真实模式：行与单元格全部经 ``ledger.qt_value`` 查询；列序 =
      :data:`LEDGER_COLUMNS`（7 列）+ 确认状态列（任务 50）；
    * 骨架模式：:class:`VerdictViewRow` 占位行（6 列，任务 4 口径）；
    * 分页：>200 行每页 100（``page_size``），两种模式同一切片逻辑。
    """

    #: 超过这个行数启用分页（docs/DESIGN.md §5）
    PAGE_THRESHOLD = 200
    #: 骨架加载态的占位行数
    SKELETON_ROWS = 8

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._rows: List[VerdictViewRow] = []
        self._ledger: Optional[VerdictLedger] = None
        self._confirm_states: List[str] = []
        self._skeleton = False
        self._page = 0
        #: 分页接口：每页 100 行（后续任务按此切片，不另起口径）
        self.page_size = 100
        self._mono_font = mono_font("font.size-sm")

    # -- 数据入口 -----------------------------------------------------------

    def set_rows(self, rows: Sequence[VerdictViewRow]) -> None:
        """骨架模式：喂占位判定行（任务 4 口径，测试保留）。"""
        self.beginResetModel()
        self._ledger = None
        self._confirm_states = []
        self._rows = list(rows)
        self._skeleton = False
        self._page = 0
        self.endResetModel()

    def set_ledger(
        self, ledger: VerdictLedger, confirm_states: Optional[Sequence[str]] = None
    ) -> None:
        """真实模式：喂 :class:`VerdictLedger`（任务 13 步骤 2）。

        ``confirm_states`` 与判定行对齐（valid/missing/stale；任务 50 确认闸）。
        """
        self.beginResetModel()
        self._rows = []
        self._ledger = ledger
        self._confirm_states = list(confirm_states or [])
        self._skeleton = False
        self._page = 0
        self.endResetModel()

    def set_skeleton(self, on: bool) -> None:
        """加载骨架态：占位行 + 空内容（顶部进度条由主窗口负责）。"""
        self.beginResetModel()
        self._skeleton = on
        if on:
            self._rows = []
            self._ledger = None
            self._confirm_states = []
            self._page = 0
        self.endResetModel()

    @property
    def ledger(self) -> Optional[VerdictLedger]:
        return self._ledger

    def _total(self) -> int:
        return self._ledger.row_count if self._ledger is not None else len(self._rows)

    def row_count_total(self) -> int:
        return self._total()

    def page_count(self) -> int:
        if self._skeleton or self._total() <= self.PAGE_THRESHOLD:
            return 1
        return max(1, math.ceil(self._total() / self.page_size))

    def set_page(self, page: int) -> None:
        page = max(0, min(int(page), self.page_count() - 1))
        if page == self._page:
            return
        self._page = page
        top_left = self.index(page * self.page_size, 0)
        bottom_right = (
            self.index(
                min((page + 1) * self.page_size, self._total()) - 1, self.columnCount() - 1
            )
            if self._total()
            else QModelIndex()
        )
        self.dataChanged.emit(top_left, bottom_right)

    def current_page(self) -> int:
        return self._page

    def is_pagination_active(self) -> bool:
        return (not self._skeleton) and self._total() > self.PAGE_THRESHOLD

    def ledger_row_for_view(self, view_row: int) -> int:
        """视图行号 → 绝对判定行号（分页偏移在模型内部消化）。"""
        if self.is_pagination_active():
            return view_row + self._page * self.page_size
        return view_row

    # -- 徽标 / 确认访问（BadgeDelegate 与面板消费） --------------------------

    def badge_spec_at(self, index: QModelIndex):
        """真实模式结论徽标列的 :class:`BadgeSpec`；其余位置返回 None。"""
        if self._ledger is None or self._skeleton or not index.isValid():
            return None
        column = index.column()
        if column >= len(LEDGER_COLUMNS):
            return None
        if LEDGER_COLUMNS[column].key != "verdict_badge":
            return None
        row_no = self.ledger_row_for_view(index.row())
        if row_no >= self._ledger.row_count:
            return None
        return self._ledger.qt_value(row_no, column, "badge")

    def confirm_state_label(self, index: QModelIndex) -> Optional[str]:
        """确认状态列的展示文本（非确认列返回 None）。"""
        if self._ledger is None or self._skeleton or not index.isValid():
            return None
        if index.column() != len(LEDGER_COLUMNS):
            return None
        row_no = self.ledger_row_for_view(index.row())
        if row_no >= len(self._confirm_states):
            return None
        state = self._confirm_states[row_no]
        return CONFIRM_STATE_LABELS.get(state, state)

    def row_tooltip(self, index: QModelIndex) -> Optional[str]:
        """行工具提示：拒判行给冲突原因（任务 13 步骤 2：如实呈现不隐藏）。"""
        if self._ledger is None or self._skeleton or not index.isValid():
            return None
        row_no = self.ledger_row_for_view(index.row())
        rows = self._ledger.rows
        if row_no >= len(rows):
            return None
        row = rows[row_no]
        if not row.clause_code:
            reason = row.operator_params.get("拒判原因", "") if row.operator_params else ""
            return f"记录级拒判（待人工）：{row.reason_code}——{reason}"
        state = (
            self._confirm_states[row_no]
            if row_no < len(self._confirm_states)
            else ""
        )
        label = CONFIRM_STATE_LABELS.get(state, "")
        return f"条款 {row.clause_code}｜{row.verdict}" + (f"｜{label}" if label else "")

    # -- QAbstractTableModel ------------------------------------------------

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        if self._skeleton:
            return self.SKELETON_ROWS
        if self.is_pagination_active():
            start = self._page * self.page_size
            return max(0, min(self.page_size, self._total() - start))
        return self._total()

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if self._ledger is not None and not self._skeleton:
            return len(LEDGER_COLUMNS) + 1  # + 确认状态列（任务 50）
        return len(VERDICT_COLUMNS)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        if self._skeleton:
            return self._skeleton_data(index, role)
        if self._ledger is not None:
            return self._ledger_data(index, role)
        return self._view_row_data(index, role)

    def _skeleton_data(self, index: QModelIndex, role: int):
        column = VERDICT_COLUMNS[index.column()]
        if role == Qt.ItemDataRole.DisplayRole:
            # 骨架行占位：等宽短横，不给假结论
            return "—" if column.field in ("evidence_lines",) else "····"
        if role == Qt.ItemDataRole.FontRole:
            return self._mono_font
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return self._alignment(column)
        return None

    def _ledger_data(self, index: QModelIndex, role: int):
        ledger = self._ledger
        assert ledger is not None
        column_index = index.column()
        row_no = self.ledger_row_for_view(index.row())
        if row_no >= ledger.row_count:
            return None

        # 确认状态列（真实模式追加列；任务 50 步骤 1）
        if column_index == len(LEDGER_COLUMNS):
            if role == Qt.ItemDataRole.DisplayRole:
                return self.confirm_state_label(index) or ""
            if role == Qt.ItemDataRole.TextAlignmentRole:
                return Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            if role == Qt.ItemDataRole.ForegroundRole:
                tk = tokens()
                state = (
                    self._confirm_states[row_no]
                    if row_no < len(self._confirm_states)
                    else ""
                )
                key = (
                    "color.manual" if state == "stale" else "color.text-muted"
                )
                return QColor(tk[key])
            return None

        column = LEDGER_COLUMNS[column_index]
        if role == Qt.ItemDataRole.DisplayRole:
            return ledger.qt_value(row_no, column.key, "display")
        if role == Qt.ItemDataRole.FontRole:
            font_token = ledger.qt_value(row_no, column.key, "font_token")
            if font_token == "font.mono":
                return self._mono_font  # 等宽 + tnum（layout.mono_font 已开特性）
            return None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            align = ledger.qt_value(row_no, column.key, "alignment")
            horizontal = (
                Qt.AlignmentFlag.AlignRight if align == "right" else Qt.AlignmentFlag.AlignLeft
            )
            return horizontal | Qt.AlignmentFlag.AlignVCenter
        if role == Qt.ItemDataRole.ToolTipRole:
            return self.row_tooltip(index)
        if role == Qt.ItemDataRole.ForegroundRole and column.key == "verdict_badge":
            spec = ledger.qt_value(row_no, column.key, "badge")
            if spec is not None:
                return QColor(tokens()[spec.fg_token])
            return None
        if role == Qt.ItemDataRole.BackgroundRole and column.key == "verdict_badge":
            spec = ledger.qt_value(row_no, column.key, "badge")
            if spec is not None:
                return QColor(tokens()[spec.bg_token])
            return None
        return None

    def _view_row_data(self, index: QModelIndex, role: int):
        column = VERDICT_COLUMNS[index.column()]
        row_no = index.row()
        if self.is_pagination_active():
            row_no += self._page * self.page_size
        if row_no >= len(self._rows):
            return None
        row = self._rows[row_no]

        if role == Qt.ItemDataRole.DisplayRole:
            if column.field == "badge_text":
                return row.badge_text
            if column.field == "fixability":
                return FIXABILITY_LABELS.get(row.fixability, row.fixability)
            return getattr(row, column.field)
        if role == Qt.ItemDataRole.FontRole and (column.mono):
            return self._mono_font
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if column.field == "badge_text":
                return Qt.AlignmentFlag.AlignCenter
            return self._alignment(column)
        if role == Qt.ItemDataRole.BackgroundRole and column.field == "badge_text":
            keys = BADGE_TOKEN_KEYS.get(row.badge)
            if keys:
                return QColor(tokens()[keys[1]])
            return None
        if role == Qt.ItemDataRole.ForegroundRole and column.field == "badge_text":
            keys = BADGE_TOKEN_KEYS.get(row.badge)
            if keys:
                return QColor(tokens()[keys[0]])
            return None
        return None

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if orientation != Qt.Orientation.Horizontal or role != Qt.ItemDataRole.DisplayRole:
            return None
        if self._ledger is not None and not self._skeleton:
            if section < len(LEDGER_COLUMNS):
                return LEDGER_COLUMNS[section].header
            if section == len(LEDGER_COLUMNS):
                return CONFIRM_COLUMN_HEADER
            return None
        if 0 <= section < len(VERDICT_COLUMNS):
            return VERDICT_COLUMNS[section].header
        return None

    @staticmethod
    def _alignment(column: ColumnSpec) -> Qt.AlignmentFlag:
        horizontal = (
            Qt.AlignmentFlag.AlignRight
            if column.right_aligned
            else Qt.AlignmentFlag.AlignLeft
        )
        return horizontal | Qt.AlignmentFlag.AlignVCenter


# ---------------------------------------------------------------------------
# 分页控件（>200 行才出现；page_size=100 接口在模型上）
# ---------------------------------------------------------------------------


class PaginationBar(QWidget):
    """判定表分页位：上一页 / 页码 / 下一页。"""

    page_changed = Signal(int)

    def __init__(self, model: VerdictTableModel, parent=None) -> None:
        super().__init__(parent)
        self._model = model
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(px("space.2"))
        self._prev = QPushButton("上一页")
        self._next = QPushButton("下一页")
        self._prev.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._next.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._label = QLabel("第 1 / 1 页")
        self._label.setProperty("variant", "muted")
        layout.addStretch(1)
        layout.addWidget(self._label)
        layout.addWidget(self._prev)
        layout.addWidget(self._next)
        self._prev.clicked.connect(lambda: self._go(-1))
        self._next.clicked.connect(lambda: self._go(+1))
        self.setVisible(False)

    def _go(self, delta: int) -> None:
        self._model.set_page(self._model.current_page() + delta)
        self.page_changed.emit(self._model.current_page())
        self.refresh()

    def refresh(self) -> None:
        active = self._model.is_pagination_active()
        self.setVisible(active)
        if active:
            self._label.setText(
                f"第 {self._model.current_page() + 1} / {self._model.page_count()} 页"
                f"（每页 {self._model.page_size} 行）"
            )
            self._prev.setEnabled(self._model.current_page() > 0)
            self._next.setEnabled(self._model.current_page() < self._model.page_count() - 1)


# ---------------------------------------------------------------------------
# 判定表面板（七态切换入口）
# ---------------------------------------------------------------------------


EMPTY_TEXT = (
    "本月还没有投递记录——把病区导出的 xlsx 拖进来，或放进投递目录 "
    "inbox/{病区}/{期间}/，或点『从 EMR 取数』；也可点『载入示例批次』先看满数据形态"
)


class VerdictTablePanel(QFrame):
    """主角面板：判定表 + 空态/错态覆盖层 + 分页位 + 确认/写回动作位。

    状态切换方法（任务 4 步骤 2 点名）：
    :meth:`show_loading` / :meth:`show_empty` / :meth:`show_error` /
    :meth:`show_data` / :meth:`show_ledger`（真实判定行，任务 13）。
    加载态的顶部进度条在主窗口顶栏，本面板只管骨架行。

    确认闸动作信号（任务 50 步骤 1，主窗口接 workflow/confirm.py）：
    ``confirm_requested`` / ``withdraw_requested`` / ``withdraw_batch_requested`` /
    ``writeback_requested``；选中行经 :meth:`selected_ledger_rows` 读取。
    """

    fetch_requested = Signal()
    retry_requested = Signal()
    row_selected = Signal(int)
    sample_load_requested = Signal()
    confirm_requested = Signal()
    withdraw_requested = Signal()
    withdraw_batch_requested = Signal()
    writeback_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setProperty("role", "panel")

        layout = QVBoxLayout(self)
        layout.setSpacing(px("space.2"))
        layout.setContentsMargins(px("space.3"), px("space.3"), px("space.3"), px("space.3"))

        header = QHBoxLayout()
        header.setSpacing(px("space.2"))
        icon_label = QLabel()
        icon_label.setPixmap(theme.icon_pixmap("clause", size=px("size.icon")))
        title = QLabel("逐条款判定表")
        title.setProperty("variant", "sectionTitle")
        caption = QLabel("主角区：行高 32px · 数值右对齐等宽 · >200 行分页")
        caption.setProperty("variant", "caption")
        header.addWidget(icon_label)
        header.addWidget(title)
        header.addWidget(caption)
        header.addStretch(1)
        layout.addLayout(header)

        # 确认闸与写回动作位（全部 secondary——全屏唯一 primary 在顶栏「按条款判定」）
        actions = QHBoxLayout()
        actions.setSpacing(px("space.2"))
        self._confirm_button = QPushButton("确认选中行")
        self._confirm_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._confirm_button.setToolTip(
            "逐条确认：选中一行即逐条确认；多选即批量确认（走 workflow/confirm.py，留审计）"
        )
        self._confirm_button.clicked.connect(self.confirm_requested.emit)
        self._withdraw_button = QPushButton("撤回选中确认")
        self._withdraw_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._withdraw_button.setToolTip("撤回所选行的确认（留审计；无确认记录会提示）")
        self._withdraw_button.clicked.connect(self.withdraw_requested.emit)
        self._withdraw_batch_button = QPushButton("整批撤回")
        self._withdraw_batch_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._withdraw_batch_button.setToolTip(
            "批次级撤回：撤掉全部确认并回到「待判定」（workflow/confirm.py withdraw_batch）"
        )
        self._withdraw_batch_button.clicked.connect(self.withdraw_batch_requested.emit)
        self._writeback_button = QPushButton("写回质控台账")
        self._writeback_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._writeback_button.setToolTip(
            "前置确认闸：全部判定行已确认才发往台账；未确认 → 「该判定尚未确认」拒发"
        )
        self._writeback_button.clicked.connect(self.writeback_requested.emit)
        for button in (
            self._confirm_button,
            self._withdraw_button,
            self._withdraw_batch_button,
            self._writeback_button,
        ):
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)

        # 表格 + 覆盖层同格叠放（覆盖层默认隐藏）
        stack = QGridLayout()
        stack.setContentsMargins(0, 0, 0, 0)
        stack.setSpacing(0)

        self._model = VerdictTableModel(self)
        self._table = QTableView()
        self._table.setModel(self._model)
        self._table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        # 多选：批量确认只作用于选中行（任务 50 步骤 1 / 4）
        self._table.setSelectionMode(QTableView.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)
        # 粘性表头：QTableView 表头不随内容滚动；这里设拉伸与默认对齐
        horizontal = self._table.horizontalHeader()
        horizontal.setStretchLastSection(True)
        horizontal.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        horizontal.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self._table.verticalHeader().setDefaultSectionSize(px("size.row-compact"))
        # 结论徽标列：浅底深字 + 左边框 + SVG 图标（任务 13 步骤 2）
        self._badge_delegate = BadgeDelegate(self._table)
        self._table.setItemDelegateForColumn(1, self._badge_delegate)
        self._table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        stack.addWidget(self._table, 0, 0)

        self._overlay = self._build_overlay()
        stack.addWidget(self._overlay, 0, 0)
        layout.addLayout(stack, 1)

        self._pagination = PaginationBar(self._model, self)
        layout.addWidget(self._pagination)

        self.show_empty()  # 骨架缺省态：空态（真实使用的第一眼）

    # -- 覆盖层（空态 / 错态） ----------------------------------------------

    def _build_overlay(self) -> QFrame:
        overlay = QFrame(self)
        overlay.setProperty("role", "panel")
        overlay.setVisible(False)
        layout = QVBoxLayout(overlay)
        layout.setSpacing(px("space.3"))
        layout.setContentsMargins(px("space.6"), px("space.6"), px("space.6"), px("space.6"))

        row = QHBoxLayout()
        row.setSpacing(px("space.2"))
        # 覆盖层图标用 16 档（SVG 只有 12/16 两档）
        self._overlay_icon = QLabel()
        self._overlay_text = QLabel()
        self._overlay_text.setWordWrap(True)
        self._overlay_text.setProperty("variant", "sectionTitle")
        row.addWidget(self._overlay_icon, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(self._overlay_text, 1)
        row.addStretch(1)
        layout.addLayout(row)

        actions = QHBoxLayout()
        actions.setSpacing(px("space.2"))
        self._overlay_action = QPushButton()
        self._overlay_action.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._overlay_action.clicked.connect(self._on_overlay_action)
        # 空态第二动作：载入示例批次（首屏有数据的真实工作台，任务 13 步骤 4）
        self._overlay_sample_action = QPushButton("载入示例批次")
        self._overlay_sample_action.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._overlay_sample_action.clicked.connect(self.sample_load_requested.emit)
        self._overlay_sample_action.setVisible(False)
        actions.addStretch(1)
        actions.addWidget(self._overlay_action)
        actions.addWidget(self._overlay_sample_action)
        actions.addStretch(1)
        layout.addLayout(actions)
        layout.addStretch(1)
        self._overlay_mode = "empty"
        return overlay

    def _on_overlay_action(self) -> None:
        # 空态 → 取数信号；错态 → 重试信号（接线 watcher 重跑，任务 51 步骤 2）
        if self._overlay_mode == "empty":
            self.fetch_requested.emit()
        else:
            self.retry_requested.emit()

    # -- 状态切换（七态） ----------------------------------------------------

    def show_loading(self) -> None:
        """加载骨架态：表格占位行（顶部进度条由主窗口顶栏显示）。"""
        self._overlay.setVisible(False)
        self._model.set_skeleton(True)
        self._pagination.refresh()

    def show_empty(self) -> None:
        """空态：文案具体到下一步动作（docs/DESIGN.md §4）。"""
        self._overlay_mode = "empty"
        self._overlay_icon.setPixmap(theme.icon_pixmap("inbox", size=px("size.icon")))
        self._overlay_text.setText(EMPTY_TEXT)
        self._overlay_action.setText("从 EMR 取数")
        self._overlay_sample_action.setVisible(True)
        self._overlay.setVisible(True)
        # 覆盖层与表格同格叠放：raise_ 保证覆盖层在表格之上（否则被主角区盖住）
        self._overlay.raise_()
        self._model.set_skeleton(False)
        self._pagination.refresh()

    def show_error(self, code: str, reason: str = "") -> None:
        """错态：错误码 + 原因 + 保留上次结果 + 重试动作（任务 51 步骤 2）。

        ``reason`` 缺省取错误码登记表的中文含义（errors.meaning）；未登记的码
        不猜，原文呈现。骨架测试断言的「取数失败：{code}／已保留上次结果／重试」
        三个子串保持不变。
        """
        if not reason:
            try:
                from core_system_check import errors as error_registry

                reason = error_registry.meaning(code)
            except KeyError:
                reason = ""
        detail = f"——{reason}" if reason else ""
        self._overlay_mode = "error"
        self._overlay_icon.setPixmap(theme.icon_pixmap("fail", size=px("size.icon")))
        self._overlay_text.setText(f"取数失败：{code}{detail}——已保留上次结果，点『重试』")
        self._overlay_action.setText("重试")
        self._overlay_sample_action.setVisible(False)
        self._overlay.setVisible(True)
        self._overlay.raise_()
        self._model.set_skeleton(False)
        self._pagination.refresh()

    def show_action_error(self, code: str, detail: str = "") -> None:
        """动作错态（确认闸 / 写回拒发，任务 50 步骤 1）：错误码 + 原因 + 重试。

        与 :meth:`show_error`（取数错态）分开：文案不带「取数失败」前缀，
        「该判定尚未确认」这类 403 语义提示原样呈现；重试按钮发
        ``retry_requested``（主窗口重发上一次被拒动作）。
        """
        self._overlay_mode = "action"
        self._overlay_icon.setPixmap(theme.icon_pixmap("fail", size=px("size.icon")))
        suffix = f"——{detail}" if detail else ""
        self._overlay_text.setText(f"{code}{suffix}。已保留上次结果，点『重试』")
        self._overlay_action.setText("重试")
        self._overlay_sample_action.setVisible(False)
        self._overlay.setVisible(True)
        self._overlay.raise_()
        self._model.set_skeleton(False)
        self._pagination.refresh()

    def show_data(self, rows: Sequence[VerdictViewRow]) -> None:
        """满数据态：喂判定行（骨架模式），隐藏覆盖层。"""
        self._overlay.setVisible(False)
        self._model.set_skeleton(False)
        self._model.set_rows(rows)
        self._pagination.refresh()

    def show_ledger(
        self, ledger: VerdictLedger, confirm_states: Optional[Sequence[str]] = None
    ) -> None:
        """满数据态（真实模式）：喂 :class:`VerdictLedger`（任务 13 步骤 2）。"""
        self._overlay.setVisible(False)
        self._model.set_skeleton(False)
        self._model.set_ledger(ledger, confirm_states=confirm_states)
        self._pagination.refresh()

    # -- 选中行（确认闸 / 证据面板消费） --------------------------------------

    def selected_ledger_rows(self) -> List[int]:
        """当前选中的绝对判定行号（分页偏移已换算；升序去重）。"""
        selection = self._table.selectionModel()
        if selection is None or self._model.ledger is None:
            return []
        rows = {index.row() for index in selection.selectedIndexes()}
        return sorted(
            self._model.ledger_row_for_view(row)
            for row in rows
            if row < self._model.rowCount()
        )

    def _on_selection_changed(self, *_args) -> None:
        rows = self.selected_ledger_rows()
        if rows:
            self.row_selected.emit(rows[0])

    # -- 只读访问（测试与后续接线用） ----------------------------------------

    def model(self) -> VerdictTableModel:
        return self._model

    def table_view(self) -> QTableView:
        return self._table

    def overlay_text_label(self) -> QLabel:
        return self._overlay_text

    def overlay_action_button(self) -> QPushButton:
        return self._overlay_action

    def overlay_sample_button(self) -> QPushButton:
        return self._overlay_sample_action

    def pagination_bar(self) -> PaginationBar:
        return self._pagination

    def confirm_button(self) -> QPushButton:
        return self._confirm_button

    def writeback_button(self) -> QPushButton:
        return self._writeback_button
