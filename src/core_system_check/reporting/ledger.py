"""判定表数据模型与证据行渲染（任务 40 · M-F 证据与产出）。

判定表是「可核对」的界面化身：每条结论都要能当场看见「出事那天的原文那一行」。
本模块**只产模型与文本**，不 import Qt —— 列序、单元格文本、角色（对齐 / 等宽 /
徽标色**令牌名**）通过 :meth:`VerdictLedger.qt_value` 查询，界面任务 13/47 拿它
直接喂 :class:`QAbstractTableModel`，令牌名到 Qt 属性的映射由界面侧完成。

纪律（uis/UI_BASELINE.md + docs/DESIGN.md）：

* 渲染代码一律经**令牌名**取值（``color.pass`` / ``font.mono`` 等），**无裸色值**；
* 结论徽标四态（达标 / 不达标 / 待人工 / 本期豁免）= 图标 + 文字 + 左边框 2px
  三重编码，颜色不单独承载含义；图标用现有 SVG 名（pass / fail / manual / info），
  **不用 emoji**；
* 数值列（观察次数 / 阈值 / 行号）右对齐 + 等宽（``font.mono``）+ tabular-nums
  （Qt 侧用 :func:`core_system_check.ui.theme.apply_tabular_nums` 落地）；
* 证据行 = 原文片段 + 行号 + 记录定位键（record_id），长文本超
  :data:`EVIDENCE_TRUNCATE_LIMIT` 截断加省略号，可展开（full / truncated 两态）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    EvidenceRef,
    VerdictRow,
)

# ---------------------------------------------------------------------------
# 令牌名常量（只写令牌名，不写色值 —— 源码扫描断言无裸色值）
# ---------------------------------------------------------------------------

#: 语义四色令牌（docs/DESIGN.md 结论四态映射）。
TOKEN_PASS = "color.pass"
TOKEN_PASS_BG = "color.pass-bg"
TOKEN_FAIL = "color.fail"
TOKEN_FAIL_BG = "color.fail-bg"
TOKEN_MANUAL = "color.manual"
TOKEN_MANUAL_BG = "color.manual-bg"
TOKEN_INFO = "color.info"
TOKEN_INFO_BG = "color.info-bg"

#: 等宽字体令牌（条款号 / 行号 / 证据行 / 数值列）。
FONT_TOKEN_MONO = "font.mono"
FONT_TOKEN_SANS = "font.sans"

#: 对齐语义（Qt 侧映射为 Qt.AlignRight / Qt.AlignLeft）。
ALIGN_RIGHT = "right"
ALIGN_LEFT = "left"

#: 证据行截断阈值（字）：超过即截断加省略号，可展开看全文。
EVIDENCE_TRUNCATE_LIMIT = 120

#: 徽标左边框宽度（px）—— 「浅底深字 + 左边框」三重编码的边框档。
BADGE_BORDER_WIDTH_PX = 2


# ---------------------------------------------------------------------------
# 结论徽标模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BadgeSpec:
    """结论徽标的描述结构：文字 + 前景 / 底色 / 边框**令牌名** + 图标名。

    浅底深字（``fg_token`` 配 ``bg_token`` 浅色底）+ 左边框
    :data:`BADGE_BORDER_WIDTH_PX` px（``border_token``）；图标走现有 SVG
    （:func:`core_system_check.ui.theme.icon_pixmap`），禁 emoji。
    """

    text: str
    fg_token: str
    bg_token: str
    border_token: str
    icon_name: str
    border_width_px: int = BADGE_BORDER_WIDTH_PX


#: 结论四态 → 徽标（达标 pass / 不达标 fail / 待人工 manual / 信息·豁免 info）。
VERDICT_BADGES: dict[str, BadgeSpec] = {
    VERDICT_PASS: BadgeSpec(VERDICT_PASS, TOKEN_PASS, TOKEN_PASS_BG, TOKEN_PASS, "pass"),
    VERDICT_FAIL: BadgeSpec(VERDICT_FAIL, TOKEN_FAIL, TOKEN_FAIL_BG, TOKEN_FAIL, "fail"),
    VERDICT_PENDING: BadgeSpec(VERDICT_PENDING, TOKEN_MANUAL, TOKEN_MANUAL_BG, TOKEN_MANUAL, "manual"),
    VERDICT_EXEMPT: BadgeSpec(VERDICT_EXEMPT, TOKEN_INFO, TOKEN_INFO_BG, TOKEN_INFO, "info"),
}


def badge_for(verdict: str) -> BadgeSpec:
    """按结论取徽标描述；未知结论直接报错，不静默兜底。"""
    try:
        return VERDICT_BADGES[verdict]
    except KeyError as exc:
        raise ValueError(f"未知结论「{verdict}」，徽标四态：{sorted(VERDICT_BADGES)}") from exc


# ---------------------------------------------------------------------------
# 证据行渲染
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvidenceLine:
    """一条渲染后的证据行：可回指原始记录（record_id + source_file + line_no）。"""

    record_id: str
    source_file: str
    line_no: int
    full_text: str
    display_text: str
    truncated: bool
    #: 等宽字体令牌名（渲染代码经令牌取值，不写死字体）。
    font_token: str = FONT_TOKEN_MONO

    @property
    def locator(self) -> str:
        """定位键展示文本：``行N · 记录号``（record_id 为空时只给行号）。"""
        if self.record_id:
            return f"行{self.line_no} · {self.record_id}"
        return f"行{self.line_no}"


def truncate_text(text: str, limit: int = EVIDENCE_TRUNCATE_LIMIT) -> tuple[str, bool]:
    """长文本截断：超 ``limit`` 字截断加省略号「…」；返回 (展示文本, 是否截断)。"""
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + "…", True


def render_evidence(ref: EvidenceRef, state: str = "truncated") -> EvidenceLine:
    """把一条 :class:`EvidenceRef` 渲染成证据行。

    ``state``：``"truncated"``（默认，超长截断）或 ``"full"``（展开态，全文）。
    """
    if state == "full":
        display, truncated = ref.text, False
    elif state == "truncated":
        display, truncated = truncate_text(ref.text)
    else:
        raise ValueError(f"未知渲染态「{state}」：只支持 truncated / full")
    return EvidenceLine(
        record_id=ref.record_id,
        source_file=ref.source_file,
        line_no=ref.line_no,
        full_text=ref.text,
        display_text=display,
        truncated=truncated,
    )


def evidence_lines_of(row: VerdictRow, state: str = "truncated") -> list[EvidenceLine]:
    """判定行的全部证据 → 证据行列表（每行带 record_id + 源文件 + 行号）。"""
    return [render_evidence(ref, state=state) for ref in row.evidence]


def format_evidence_cell(lines: Sequence[EvidenceLine], state: str = "truncated") -> str:
    """证据列的单元格文本：``[行号 · 记录号] 原文片段``，多条以「 ⏎ 」分隔。

    ``state="full"`` 时用展开态文本（调用方先以 full 态渲染）。
    """
    if not lines:
        return ""
    parts = []
    for line in lines:
        if line.truncated and state == "truncated":
            parts.append(f"[{line.locator}] {line.display_text}")
        else:
            parts.append(f"[{line.locator}] {line.full_text}")
    return " ⏎ ".join(parts)


# ---------------------------------------------------------------------------
# 判定表列定义与数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LedgerColumn:
    """一列的定义：键 / 表头 / 对齐令牌 / 字体令牌 / 是否 tabular-nums / 角色。"""

    key: str
    header: str
    align: str
    font_token: str
    tabular_nums: bool
    role: str  # text / badge / evidence / path


#: 判定表列序（任务 40 步骤 1 的六列 + 数值列「观察次数」——数值右对齐 + 等宽 +
#: tabular-nums 的载体；界面任务 13/47 可按 ``key`` 取用或隐藏）。
LEDGER_COLUMNS: tuple[LedgerColumn, ...] = (
    LedgerColumn("clause_code", "条款号", ALIGN_LEFT, FONT_TOKEN_MONO, False, "text"),
    LedgerColumn("verdict_badge", "结论徽标", ALIGN_LEFT, FONT_TOKEN_SANS, False, "badge"),
    LedgerColumn("basis_summary", "依据条文摘要", ALIGN_LEFT, FONT_TOKEN_SANS, False, "text"),
    LedgerColumn("evidence", "证据行", ALIGN_LEFT, FONT_TOKEN_MONO, False, "evidence"),
    LedgerColumn("observed_count", "观察次数", ALIGN_RIGHT, FONT_TOKEN_MONO, True, "text"),
    LedgerColumn("fixability", "可否自动整改", ALIGN_LEFT, FONT_TOKEN_SANS, False, "text"),
    LedgerColumn("decision_path", "判定路径", ALIGN_LEFT, FONT_TOKEN_SANS, False, "path"),
)

#: 可否自动整改三态的展示文案（catalog.fixability → 中文档名）。
FIXABILITY_LABELS = {"auto": "可自动整改", "manual": "需人工整改", "exempt": "本期豁免"}


class VerdictLedger:
    """判定表数据模型：判定行集合 → 列序 / 单元格文本 / 角色查询。

    用法（界面侧）::

        ledger = VerdictLedger(rows)
        ledger.header(col)          # 表头
        ledger.cell(row, "clause_code")
        ledger.badge(row)           # BadgeSpec（令牌名 + 图标名）
        ledger.qt_value(row, col, "alignment")  # → Qt.AlignRight 等由界面映射
    """

    def __init__(self, rows: Sequence[VerdictRow]) -> None:
        self._rows: list[VerdictRow] = list(rows)

    # --- 结构 ---

    @property
    def rows(self) -> tuple[VerdictRow, ...]:
        return tuple(self._rows)

    @property
    def columns(self) -> tuple[LedgerColumn, ...]:
        return LEDGER_COLUMNS

    @property
    def row_count(self) -> int:
        return len(self._rows)

    @property
    def column_count(self) -> int:
        return len(LEDGER_COLUMNS)

    def column_index(self, key: str) -> int:
        for index, column in enumerate(LEDGER_COLUMNS):
            if column.key == key:
                return index
        raise KeyError(f"判定表无此列：{key}")

    def header(self, col: int | str) -> str:
        column = self._column_of(col)
        return column.header

    def _column_of(self, col: int | str) -> LedgerColumn:
        if isinstance(col, int):
            return LEDGER_COLUMNS[col]
        return next(c for c in LEDGER_COLUMNS if c.key == col)

    # --- 单元格 ---

    def badge(self, row: int) -> BadgeSpec:
        """该判定行结论的徽标描述（四态齐全，各带 icon 与令牌名）。"""
        return badge_for(self._rows[row].verdict)

    def cell(self, row: int, col: int | str) -> str:
        """单元格文本（Qt DisplayRole 等价物）。"""
        verdict = self._rows[row]
        column = self._column_of(col)
        key = column.key
        if key == "clause_code":
            return verdict.clause_code or "（拒判）"
        if key == "verdict_badge":
            return verdict.verdict
        if key == "basis_summary":
            return f"{verdict.basis_no} · {verdict.basis_clause}：{verdict.basis_text}"
        if key == "evidence":
            return format_evidence_cell(evidence_lines_of(verdict), state="truncated")
        if key == "observed_count":
            return "" if verdict.observed_count is None else str(verdict.observed_count)
        if key == "fixability":
            return FIXABILITY_LABELS.get(verdict.fixability, verdict.fixability)
        if key == "decision_path":
            return " → ".join(verdict.decision_path)
        raise KeyError(f"未知列键：{key}")  # pragma: no cover - 列定义受本模块控制

    def evidence_full(self, row: int) -> str:
        """证据列的展开态文本（full 态渲染，供「点击展开」消费）。"""
        return format_evidence_cell(evidence_lines_of(self._rows[row], state="full"), state="full")

    def evidence_lines(self, row: int, state: str = "truncated") -> list[EvidenceLine]:
        """该行的证据行对象（每行带 record_id + source_file + line_no，可回指）。"""
        return evidence_lines_of(self._rows[row], state=state)

    # --- 角色查询（喂 QAbstractTableModel 的接口） ---

    def column_role(self, col: int | str) -> dict:
        """列角色：对齐 / 字体令牌 / tabular-nums（只给令牌名，不给色值）。"""
        column = self._column_of(col)
        return {
            "key": column.key,
            "header": column.header,
            "align": column.align,
            "font_token": column.font_token,
            "tabular_nums": column.tabular_nums,
            "role": column.role,
        }

    def qt_value(self, row: int, col: int | str, role: str) -> Optional[object]:
        """按角色取单元格值 / 令牌名（Qt 接线由界面任务 13/47 消费）。

        支持的 ``role``：

        * ``display`` —— 单元格文本；
        * ``alignment`` —— ``"right"`` / ``"left"``（界面映射 Qt.AlignmentFlag）；
        * ``font_token`` —— ``"font.mono"`` / ``"font.sans"``（界面经令牌取字体）；
        * ``tabular_nums`` —— bool（界面调 ``theme.apply_tabular_nums``）；
        * ``badge`` —— :class:`BadgeSpec`（仅结论徽标列；界面把 fg/bg/border
          令牌名换成色值、icon_name 换成 QIcon，**本模型不含任何色值**）。
        """
        column = self._column_of(col)
        if role == "display":
            return self.cell(row, col)
        if role == "alignment":
            return column.align
        if role == "font_token":
            return column.font_token
        if role == "tabular_nums":
            return column.tabular_nums
        if role == "badge":
            if column.key != "verdict_badge":
                return None
            return self.badge(row)
        raise ValueError(f"未知角色：{role}")


__all__ = [
    "ALIGN_LEFT",
    "ALIGN_RIGHT",
    "BADGE_BORDER_WIDTH_PX",
    "EVIDENCE_TRUNCATE_LIMIT",
    "FIXABILITY_LABELS",
    "FONT_TOKEN_MONO",
    "FONT_TOKEN_SANS",
    "LEDGER_COLUMNS",
    "TOKEN_FAIL",
    "TOKEN_FAIL_BG",
    "TOKEN_INFO",
    "TOKEN_INFO_BG",
    "TOKEN_MANUAL",
    "TOKEN_MANUAL_BG",
    "TOKEN_PASS",
    "TOKEN_PASS_BG",
    "VERDICT_BADGES",
    "BadgeSpec",
    "EvidenceLine",
    "LedgerColumn",
    "VerdictLedger",
    "badge_for",
    "evidence_lines_of",
    "format_evidence_cell",
    "render_evidence",
    "truncate_text",
]