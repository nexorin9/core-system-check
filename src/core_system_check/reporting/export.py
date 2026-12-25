"""《本批核查底稿》导出。

导出的是一份逐行可回指原始记录的底稿：条款号 / 结论 / 依据条文 / 证据行 / 算子参数 /
规则集版本 / 判定路径。每行带源文件与行号，能定位回「出事那天的原文那一行」。

编码用 ``utf-8-sig``（带 BOM）：院内 Windows 终端上的 Excel 双击打开不乱码。

任务 12 扩展（M-F 证据与产出）：

* :func:`write_verdicts_csv_ext` —— 原 ``cli.write_verdicts_csv_ext`` **收敛进本模块**
  （列 = ``VERDICT_COLUMNS`` + 「分母口径说明」，拒判行也能落盘），``check`` 子命令
  输出与产物保持不变；
* :func:`write_workbook_csv` / :func:`write_workbook_xlsx` —— 《本批核查底稿》
  csv + xlsx 双导出：列含 条款号 / 结论 / 依据条文 / 证据行 / 算子参数 / 规则集版本 /
  确认人 / 确认时间 / 判定路径 / 豁免理由 + 既有列 + 「分母口径说明」；
* **豁免单列**（分区方案写明）：xlsx 单独 sheet「本期豁免」；csv 在主分区之后加
  分区注释行 ``# ——`` 再落豁免行；豁免行注明理由，**不计入达成率分子**；
* **脱敏**：:func:`mask_inpatient_no` 按院内脱敏规则把住院号掩码为「脱敏样例-末4位」
  式占位，导出物不含可识别患者明细。
"""

from __future__ import annotations

import csv
import pathlib
from dataclasses import dataclass
from typing import Iterable, Sequence

from core_system_check.adapters.base import RowError
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    DENOMINATOR_NOTE,
    VerdictRow,
)

VERDICT_COLUMNS = (
    "条款号",
    "依据文号",
    "依据条款",
    "依据条文摘要",
    "病区编码",
    "医师工号",
    "医师姓名",
    "日期",
    "是否工作日",
    "结论",
    "原因码",
    "观察次数",
    "阈值",
    "可否自动整改",
    "证据行号",
    "证据原文",
    "算子参数",
    "判定路径",
    "条款达成率",
    "规则集版本",
    "来源文件",
)

ERROR_COLUMNS = ("来源文件", "行号", "错误码", "错误说明", "原始行")

#: 底稿列 = 导出层固定列 + 「分母口径说明」（任务 32：口径说明随判定行落库 / 导出）。
#: ``check`` 子命令的 csv 产物用这组列（收敛自原 cli.VERDICT_COLUMNS_EXT）。
VERDICT_COLUMNS_EXT = tuple(VERDICT_COLUMNS) + ("分母口径说明",)

#: 《本批核查底稿》完整列（任务 12）：既有 21 列 + 分母口径说明 + 豁免 / 确认 /
#: 回指 / 脱敏列。每行可回指原始记录（证据行号 / 证据原文 / 来源文件 / 记录编号）。
WORKBOOK_COLUMNS = VERDICT_COLUMNS_EXT + (
    "豁免理由",
    "确认人",
    "确认时间",
    "记录编号",
    "住院号（脱敏）",
)

#: 确认记录映射的键形态：(条款号, 病区编码, 医师工号, 日期 ISO 或空)。
ConfirmationKey = tuple[str, str, str, str]

#: 降级批导出追加列（任务 38「三处显式可见」之第三处：窗口徽标 + 批次摘要 + 导出行）。
#: 提供 ``degraded_annotation`` 时底稿列尾追加 批次降级 / 降级说明 两列。
WORKBOOK_COLUMNS_DEGRADED = WORKBOOK_COLUMNS + ("批次降级", "降级说明")


def _degraded_cells(annotation: dict | None) -> tuple[str, str]:
    """降级标注单元格 (批次降级, 降级说明)；无标注返回空元组（列不追加）。"""
    if not annotation or not annotation.get("degraded"):
        return ()
    affected = "、".join(str(item) for item in (annotation.get("affected_clauses") or ()))
    reason = str(annotation.get("degraded_reason") or "").strip()
    note = str(annotation.get("note") or "").strip() or "降级批"
    parts = []
    if reason:
        parts.append(f"reason={reason}")
    if affected:
        parts.append(f"affected_clauses={affected}")
    text = f"{note}（{'；'.join(parts)}）" if parts else note
    return ("是", text)


def _threshold_cell(value: object) -> str:
    """阈值单元格：None → 空；{amount, unit} → 「24 hour」；其余 → str。"""
    if value is None:
        return ""
    if isinstance(value, dict):
        return f"{value.get('amount')} {value.get('unit')}"
    return str(value)


def mask_inpatient_no(value: str | None) -> str:
    """住院号脱敏（院内脱敏规则）：掩码为「脱敏样例-末4位」式占位。

    导出物不含可识别患者明细：真实住院号一律经本函数处理后落盘；空值 / 已是
    占位的原样返回（不重复掩码）。
    """
    text = (value or "").strip()
    if not text:
        return ""
    if text.startswith("脱敏样例-"):
        return text
    return f"脱敏样例-{text[-4:]}"


def exemption_reason_of(verdict: VerdictRow) -> str:
    """豁免理由：流水线把批次豁免理由落在 operator_params["豁免依据"]。"""
    reason = str(verdict.operator_params.get("豁免依据", "") or "").strip()
    if reason:
        return reason
    if verdict.verdict == VERDICT_EXEMPT:
        return "（待质控员回填——豁免必须留理由）"
    return ""


def record_ids_of(verdict: VerdictRow) -> str:
    """记录编号（回指定位键）：subject_id 优先，其次证据行 record_id 去重拼接。"""
    if verdict.subject_id:
        return verdict.subject_id
    seen: list[str] = []
    for ref in verdict.evidence:
        if ref.record_id and ref.record_id not in seen:
            seen.append(ref.record_id)
    return "；".join(seen)


def split_exempt(verdicts: Sequence[VerdictRow]) -> tuple[list[VerdictRow], list[VerdictRow]]:
    """把判定行分成（正常分区, 豁免分区）：verdict=本期豁免 进豁免分区。"""
    normal = [row for row in verdicts if row.verdict != VERDICT_EXEMPT]
    exempt = [row for row in verdicts if row.verdict == VERDICT_EXEMPT]
    return normal, exempt


@dataclass(frozen=True)
class WorkbookExportResult:
    """一次底稿导出的产物摘要（CLI 打印用）。"""

    path: pathlib.Path
    normal_rows: int
    exempt_rows: int

    @property
    def total_rows(self) -> int:
        return self.normal_rows + self.exempt_rows


def _workbook_row_of(
    verdict: VerdictRow,
    rate_cell: str,
    confirmation: tuple[str, str] | None,
    inpatient_cell: str,
    degraded_cells: tuple[str, str] = (),
) -> dict[str, str]:
    """《本批核查底稿》单行（确认人 / 确认时间 / 豁免理由 / 记录编号 / 脱敏住院号）。"""
    row = {
        "条款号": verdict.clause_code,
        "依据文号": verdict.basis_no,
        "依据条款": verdict.basis_clause,
        "依据条文摘要": verdict.basis_text,
        "病区编码": verdict.ward_code,
        "医师工号": verdict.staff_id,
        "医师姓名": verdict.staff_name,
        "日期": "" if verdict.day is None else verdict.day.isoformat(),
        "是否工作日": "" if verdict.is_workday is None else ("是" if verdict.is_workday else "否"),
        "结论": verdict.verdict,
        "原因码": verdict.reason_code,
        "观察次数": "" if verdict.observed_count is None else str(verdict.observed_count),
        "阈值": _threshold_cell(verdict.threshold),
        "可否自动整改": verdict.fixability,
        "证据行号": verdict.evidence_line_no,
        "证据原文": verdict.evidence_text,
        "算子参数": "；".join(f"{k}={v}" for k, v in verdict.operator_params.items()),
        "判定路径": " → ".join(verdict.decision_path),
        "条款达成率": rate_cell,
        "规则集版本": verdict.rule_set_version,
        "来源文件": verdict.source_file,
        "分母口径说明": verdict.denominator_note or DENOMINATOR_NOTE,
        "豁免理由": exemption_reason_of(verdict),
        "确认人": confirmation[0] if confirmation else "",
        "确认时间": confirmation[1] if confirmation else "",
        "记录编号": record_ids_of(verdict),
        "住院号（脱敏）": inpatient_cell,
    }
    if degraded_cells:
        row["批次降级"] = degraded_cells[0]
        row["降级说明"] = degraded_cells[1]
    return row


def _rate_cell(verdict: VerdictRow, rates: dict[str, dict]) -> str:
    """达成率单元格：拒判行（条款号空）给空，避免伪装成有判定。"""
    if not verdict.clause_code:
        return ""
    rate = rates.get(verdict.clause_code, {}).get("rate")
    return "" if rate is None else f"{rate:.0%}"


def _confirmations_of(
    verdict: VerdictRow,
    confirmations: dict[ConfirmationKey, tuple[str, str]] | None,
) -> tuple[str, str] | None:
    if not confirmations:
        return None
    day = "" if verdict.day is None else verdict.day.isoformat()
    return confirmations.get((verdict.clause_code, verdict.ward_code, verdict.staff_id, day))


def _inpatient_cell(
    verdict: VerdictRow,
    inpatient_by_record: dict[str, str] | None,
) -> str:
    """脱敏住院号：按记录编号查原始住院号再掩码；查不到给空。"""
    if not inpatient_by_record:
        return ""
    record_id = verdict.subject_id or (verdict.evidence[0].record_id if verdict.evidence else "")
    return mask_inpatient_no(inpatient_by_record.get(record_id, ""))


def write_verdicts_csv_ext(
    path: str | pathlib.Path,
    verdicts: Sequence[VerdictRow],
    rates: dict[str, dict],
) -> pathlib.Path:
    """《本批核查底稿》导出（``check`` 子命令产物；自 cli.py 收敛，行为不变）。

    与 :func:`write_verdicts_csv` 同列同编码（utf-8-sig，Excel 双击不乱码），
    另加两点：① 拒判行（条款号空、日期可能为 None）也能落盘；② 「分母口径说明」
    列随行走 —— 事后能解释某月达成率的分母为何是这个数。
    """
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(VERDICT_COLUMNS_EXT)
        for verdict in verdicts:
            rate = rates.get(verdict.clause_code, {}).get("rate")
            rate_cell = "" if not verdict.clause_code else f"{rate:.0%}"
            writer.writerow(
                [
                    verdict.clause_code,
                    verdict.basis_no,
                    verdict.basis_clause,
                    verdict.basis_text,
                    verdict.ward_code,
                    verdict.staff_id,
                    verdict.staff_name,
                    verdict.day.isoformat() if verdict.day else "",
                    "" if verdict.is_workday is None else ("是" if verdict.is_workday else "否"),
                    verdict.verdict,
                    verdict.reason_code,
                    "" if verdict.observed_count is None else str(verdict.observed_count),
                    _threshold_cell(verdict.threshold),
                    verdict.fixability,
                    verdict.evidence_line_no,
                    verdict.evidence_text,
                    "；".join(f"{k}={v}" for k, v in verdict.operator_params.items()),
                    " → ".join(verdict.decision_path),
                    rate_cell,
                    verdict.rule_set_version,
                    verdict.source_file,
                    verdict.denominator_note,
                ]
            )
    return target


#: csv 豁免分区注释行（分区方案：csv 用注释行分区，xlsx 用单独 sheet）。
EXEMPT_PARTITION_MARKER = (
    "# —— 以下为本期豁免分区（豁免条目不计入达成率分子，理由见「豁免理由」列）——"
)


def write_workbook_csv(
    path: str | pathlib.Path,
    verdicts: Sequence[VerdictRow],
    rates: dict[str, dict],
    *,
    confirmations: dict[ConfirmationKey, tuple[str, str]] | None = None,
    inpatient_by_record: dict[str, str] | None = None,
    degraded_annotation: dict | None = None,
) -> WorkbookExportResult:
    """《本批核查底稿》csv 版：正常分区 + 豁免分区（注释行分隔）。

    ``degraded_annotation``（semantics/degrade.degraded_export_annotation 的产物）
    提供时，列尾追加「批次降级 / 降级说明」两列并逐行标注——降级批在导出物中
    显式可见，不静默。
    """
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    columns = WORKBOOK_COLUMNS_DEGRADED if degraded_annotation else WORKBOOK_COLUMNS
    degraded_cells = _degraded_cells(degraded_annotation)
    normal, exempt = split_exempt(verdicts)
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for verdict in normal:
            writer.writerow(
                [
                    _workbook_row_of(
                        verdict,
                        _rate_cell(verdict, rates),
                        _confirmations_of(verdict, confirmations),
                        _inpatient_cell(verdict, inpatient_by_record),
                        degraded_cells,
                    )[column]
                    for column in columns
                ]
            )
        if exempt:
            writer.writerow([EXEMPT_PARTITION_MARKER])
            for verdict in exempt:
                writer.writerow(
                    [
                        _workbook_row_of(
                            verdict,
                            _rate_cell(verdict, rates),
                            _confirmations_of(verdict, confirmations),
                            _inpatient_cell(verdict, inpatient_by_record),
                            degraded_cells,
                        )[column]
                        for column in columns
                    ]
                )
    return WorkbookExportResult(path=target, normal_rows=len(normal), exempt_rows=len(exempt))


def _header_style(tokens) -> dict:
    """xlsx 表头样式（色值运行时取自设计令牌，源码无裸色值）。"""
    return {
        "fill": tokens["color.surface-muted"],
        "font_color": tokens["color.text-muted"],
        "border": tokens["color.border-strong"],
    }


def write_workbook_xlsx(
    path: str | pathlib.Path,
    verdicts: Sequence[VerdictRow],
    rates: dict[str, dict],
    *,
    confirmations: dict[ConfirmationKey, tuple[str, str]] | None = None,
    inpatient_by_record: dict[str, str] | None = None,
    degraded_annotation: dict | None = None,
) -> WorkbookExportResult:
    """《本批核查底稿》xlsx 版（openpyxl）。

    * sheet「核查底稿」：正常判定行（粘性表头 = 冻结首行；数值列右对齐）；
    * sheet「本期豁免」：豁免行独立分区，注明豁免理由，不计入达成率分子；
    * 表头样式走设计令牌色值（``ui/theme.load_tokens()``），源码仍无裸色值；
    * ``degraded_annotation`` 提供时列尾追加「批次降级 / 降级说明」两列并逐行标注。
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    from core_system_check.ui.theme import load_tokens

    tokens = load_tokens()
    style = _header_style(tokens)
    header_fill = PatternFill(
        start_color=style["fill"].lstrip("#"),
        end_color=style["fill"].lstrip("#"),
        fill_type="solid",
    )
    header_font = Font(color=style["font_color"].lstrip("#"), bold=True)

    workbook = Workbook()
    columns = WORKBOOK_COLUMNS_DEGRADED if degraded_annotation else WORKBOOK_COLUMNS
    degraded_cells = _degraded_cells(degraded_annotation)
    normal, exempt = split_exempt(verdicts)

    def fill_sheet(sheet, rows: Sequence[VerdictRow]) -> None:
        sheet.append(list(columns))
        for cell in sheet[1]:
            cell.fill = header_fill
            cell.font = header_font
        numeric_columns = {columns.index("观察次数") + 1}
        for verdict in rows:
            row_dict = _workbook_row_of(
                verdict,
                _rate_cell(verdict, rates),
                _confirmations_of(verdict, confirmations),
                _inpatient_cell(verdict, inpatient_by_record),
                degraded_cells,
            )
            sheet.append([row_dict[column] for column in columns])
            for row_cells in sheet.iter_rows(min_row=sheet.max_row, max_row=sheet.max_row):
                for index, cell in enumerate(row_cells, start=1):
                    if index in numeric_columns:
                        cell.alignment = Alignment(horizontal="right")
        sheet.freeze_panes = "A2"  # 粘性表头
        for index, column in enumerate(columns, start=1):
            sheet.column_dimensions[get_column_letter(index)].width = max(10, min(40, len(column) * 2 + 4))

    sheet_main = workbook.active
    sheet_main.title = "核查底稿"
    fill_sheet(sheet_main, normal)
    if exempt:
        sheet_exempt = workbook.create_sheet("本期豁免")
        fill_sheet(sheet_exempt, exempt)

    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(target)
    return WorkbookExportResult(path=target, normal_rows=len(normal), exempt_rows=len(exempt))


def _row_of(verdict: VerdictRow, rate: float) -> dict[str, str]:
    return {
        "条款号": verdict.clause_code,
        "依据文号": verdict.basis_no,
        "依据条款": verdict.basis_clause,
        "依据条文摘要": verdict.basis_text,
        "病区编码": verdict.ward_code,
        "医师工号": verdict.staff_id,
        "医师姓名": verdict.staff_name,
        "日期": verdict.day.isoformat(),
        "是否工作日": "" if verdict.is_workday is None else ("是" if verdict.is_workday else "否"),
        "结论": verdict.verdict,
        "原因码": verdict.reason_code,
        "观察次数": "" if verdict.observed_count is None else str(verdict.observed_count),
        "阈值": str(verdict.threshold),
        "可否自动整改": verdict.fixability,
        "证据行号": verdict.evidence_line_no,
        "证据原文": verdict.evidence_text,
        "算子参数": "；".join(f"{k}={v}" for k, v in verdict.operator_params.items()),
        "判定路径": " → ".join(verdict.decision_path),
        "条款达成率": f"{rate:.0%}",
        "规则集版本": verdict.rule_set_version,
        "来源文件": verdict.source_file,
    }


def write_verdicts_csv(
    path: str | pathlib.Path,
    verdicts: Sequence[VerdictRow],
    rates: dict[str, dict],
) -> pathlib.Path:
    """导出判定底稿 csv。"""
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(VERDICT_COLUMNS))
        writer.writeheader()
        for verdict in verdicts:
            rate = rates.get(verdict.clause_code, {}).get("rate", 0.0)
            writer.writerow(_row_of(verdict, rate))
    return target


def write_errors_csv(path: str | pathlib.Path, errors: Iterable[RowError]) -> pathlib.Path:
    """导出解析错误清单（坏行逐行带行号，绝不静默丢弃）。"""
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(ERROR_COLUMNS))
        writer.writeheader()
        for error in errors:
            writer.writerow(
                {
                    "来源文件": error.source_file,
                    "行号": str(error.line_no),
                    "错误码": error.code,
                    "错误说明": error.detail,
                    "原始行": error.raw,
                }
            )
    return target
