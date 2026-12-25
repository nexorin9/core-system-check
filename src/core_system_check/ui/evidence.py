# -*- coding: utf-8 -*-
"""右侧证据面板（任务 4 骨架 + 任务 47 真实证据接线）。

等宽文本块：原文片段 + 行号（``font.mono`` 令牌 + ``tnum``，
docs/DESIGN.md §3——证据行号必须等宽右对齐，方便逐行核对）。

真实模式（任务 47 步骤 1）：点判定行 → 面板显示

* **原文片段 + 行号 + 记录定位键（record_id）**——经
  :meth:`VerdictLedger.evidence_lines` 渲染（truncated / full 两态，
  长文本超 :data:`EVIDENCE_TRUNCATE_LIMIT` 截断加省略号，可展开）；
* **依据条文**——判定行的 basis_doc / basis_no / basis_clause / basis_text；
* **算子参数**——operator_params 逐键呈现（拒判行的「拒判节点 / 拒判原因 /
  记录编号」也在其中，如实呈现不隐藏）。

**行号与源文件一致**：EvidenceLine.line_no 即解析时记录的源文件行号
（tests/test_ui_evidence_trend.py 断言：点某行 → 面板行号 == 源文件该行号）。

样式纪律：无裸色值、无 emoji；等宽字体经 ``layout.mono_font``（font.mono 令牌）。
"""

from __future__ import annotations

from typing import Optional, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from core_system_check.reporting.ledger import (
    EVIDENCE_TRUNCATE_LIMIT,
    EvidenceLine,
    VerdictLedger,
)
from core_system_check.ui import theme
from core_system_check.ui.layout import mono_font, px


class EvidencePanel(QFrame):
    """证据面板：标题 + 说明 + 等宽原文块 + 展开/收起动作。"""

    #: 展开态切换（主窗口可接动效/日志；任务 47 步骤 1）
    expand_toggled = Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setProperty("role", "panel")
        self._ledger: Optional[VerdictLedger] = None
        self._row_index: int = -1
        self._expanded = False

        layout = QVBoxLayout(self)
        layout.setSpacing(px("space.2"))
        layout.setContentsMargins(px("space.3"), px("space.3"), px("space.3"), px("space.3"))

        header = QHBoxLayout()
        header.setSpacing(px("space.1"))
        icon_label = QLabel()
        icon_label.setPixmap(theme.icon_pixmap("evidence", size=px("size.icon")))
        title = QLabel("证据")
        title.setProperty("variant", "sectionTitle")
        header.addWidget(icon_label)
        header.addWidget(title)
        header.addStretch(1)
        layout.addLayout(header)

        caption = QLabel("点开判定行，这里显示出事那天的原文那一行（含行号与记录定位键）")
        caption.setProperty("variant", "muted")
        caption.setWordWrap(True)
        layout.addWidget(caption)

        self._text = QPlainTextEdit()
        self._text.setReadOnly(True)
        # 等宽 + tnum：字体走 font.mono 令牌（UI_BASELINE §8：高 DPI 交给布局，不写死像素）
        self._text.setFont(mono_font("font.size-sm"))
        self._text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self._text.setPlaceholderText("暂无证据——先跑一个批次")
        self._text.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout.addWidget(self._text, 1)

        # 展开/收起（长文本截断可展开，任务 47 步骤 1）
        action_row = QHBoxLayout()
        action_row.setSpacing(px("space.2"))
        self._expand_button = QPushButton("展开全文")
        self._expand_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._expand_button.setToolTip(
            f"证据行超过 {EVIDENCE_TRUNCATE_LIMIT} 字截断；展开看全文（行号不变，可回指源文件）"
        )
        self._expand_button.setVisible(False)
        self._expand_button.clicked.connect(self._on_expand_clicked)
        self._truncated_label = QLabel("")
        self._truncated_label.setProperty("variant", "caption")
        action_row.addWidget(self._expand_button)
        action_row.addWidget(self._truncated_label)
        action_row.addStretch(1)
        layout.addLayout(action_row)

    # -- 数据入口 -----------------------------------------------------------

    def set_evidence(self, lines: Sequence[str]) -> None:
        """填充证据片段（每行形如 ``118 | 原文……``；骨架口径保留）。"""
        self._ledger = None
        self._row_index = -1
        self._text.setPlainText("\n".join(lines))
        self._expand_button.setVisible(False)
        self._truncated_label.setText("")

    def show_verdict(
        self, ledger: VerdictLedger, row_index: int, *, expanded: Optional[bool] = None
    ) -> None:
        """真实模式：显示一条判定行的证据（任务 47 步骤 1）。

        ``expanded`` 缺省沿用面板当前展开态；渲染经
        :meth:`VerdictLedger.evidence_lines`（truncated / full 两态）。
        """
        if row_index < 0 or row_index >= ledger.row_count:
            self.show_placeholder()
            return
        self._ledger = ledger
        self._row_index = row_index
        if expanded is not None:
            self._expanded = expanded
        self._render()

    def show_placeholder(self) -> None:
        """空态：清空并回到占位文案（placeholder 即下一步动作说明）。"""
        self._ledger = None
        self._row_index = -1
        self._text.clear()
        self._expand_button.setVisible(False)
        self._truncated_label.setText("")

    # 骨架兼容入口（主窗口无 workbench 时沿用）
    def show_empty(self) -> None:
        self.show_placeholder()

    # -- 内部 ---------------------------------------------------------------

    def _on_expand_clicked(self) -> None:
        if self._ledger is None or self._row_index < 0:
            return
        self._expanded = not self._expanded
        self.expand_toggled.emit(self._expanded)
        self._render()

    def _render(self) -> None:
        ledger = self._ledger
        assert ledger is not None
        row = ledger.rows[self._row_index]
        state = "full" if self._expanded else "truncated"
        lines: Sequence[EvidenceLine] = ledger.evidence_lines(self._row_index, state)

        blocks: list[str] = []
        clause = row.clause_code or "（拒判）"
        blocks.append(f"条款 {clause}｜{row.verdict}")
        if row.reason_code:
            blocks.append(f"原因码｜{row.reason_code}")
        blocks.append(
            f"依据｜{row.basis_doc} · {row.basis_no} · {row.basis_clause}"
            if row.basis_doc
            else f"依据｜{row.basis_text}"
        )
        if row.basis_text:
            blocks.append(f"条文｜{row.basis_text}")

        if lines:
            blocks.append(f"证据行（{len(lines)} 条，行号回指源文件）：")
            for line in lines:
                locator = line.locator  # 「行N · 记录号」
                blocks.append(f"  [{locator}] {line.display_text}")
        else:
            blocks.append("证据行｜（本行无证据——拒判/口径缺失等，见原因码与算子参数）")

        if row.operator_params:
            blocks.append("算子参数：")
            for key, value in row.operator_params.items():
                blocks.append(f"  {key}：{value}")

        self._text.setPlainText("\n".join(blocks))

        # 截断提示与展开按钮（有截断行才出现）
        truncated_any = any(line.truncated for line in ledger.evidence_lines(self._row_index, "truncated"))
        self._expand_button.setVisible(truncated_any)
        self._expand_button.setText("收起全文" if self._expanded else "展开全文")
        if truncated_any:
            self._truncated_label.setText(
                f"长文本超过 {EVIDENCE_TRUNCATE_LIMIT} 字已截断" if not self._expanded else "已展开全文"
            )
        else:
            self._truncated_label.setText("")

    def text_block(self) -> QPlainTextEdit:
        return self._text

    def expand_button(self) -> QPushButton:
        return self._expand_button

    def current_row_index(self) -> int:
        return self._row_index


def skeleton_evidence_lines() -> list[str]:
    """骨架占位证据行（行号指回样例文件形态，非真实业务数据）。"""
    return [
        "118 | 2026-03-04 上午 王某某 查房记录：今日查房 2 次，上级医师查看患者并记录。",
        "119 | 2026-03-04 下午 李某某 查房记录：术后患者复查，处置意见已入病历。",
        "126 | 2026-03-08（非工作日） 无查房记录——当日排班有槽位但未见执行。",
    ]