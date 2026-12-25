"""《本批核查底稿》导出测试（任务 12 · M-F 证据与产出）。

守六件事：

* 导出行数与判定行数一致（豁免分区另计）；
* 每行可回指原始记录（证据行号回指源文件断言 + 记录编号定位键）；
* 导出内容与判定行逐字段相等；
* 豁免行分区单列（csv 分区注释行 / xlsx 单独 sheet）并注明理由；
* xlsx 可被 openpyxl 读回且列齐；
* 脱敏掩码生效（住院号 → 「脱敏样例-末4位」，导出物不含可识别患者明细）。

另：``write_verdicts_csv_ext`` 自 cli.py 收敛进 reporting/export.py 后行为不变
（列 = VERDICT_COLUMNS + 「分母口径说明」，拒判行可落盘）。
"""

from __future__ import annotations

import csv
import pathlib
import re

import pytest

from core_system_check.adapters.file_drop import read_duty_slots, read_records
from core_system_check.clauses.catalog import load_catalog
from core_system_check.engine.pipeline import run_records
from core_system_check.engine.verdicts import (
    DENOMINATOR_NOTE,
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VerdictRow,
    compliance_by_clause,
)
from core_system_check.reporting import export as export_mod
from core_system_check.reporting.export import (
    EXEMPT_PARTITION_MARKER,
    VERDICT_COLUMNS,
    VERDICT_COLUMNS_EXT,
    WORKBOOK_COLUMNS,
    mask_inpatient_no,
    split_exempt,
    write_verdicts_csv_ext,
    write_workbook_csv,
    write_workbook_xlsx,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests" / "samples" / "ward_round_export.csv"
ROSTER = ROOT / "tests" / "samples" / "ward_duty_roster.csv"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")


# ---------------------------------------------------------------------------
# fixture：真跑样例批次（带一条 CS-R01 批次豁免 → 豁免分区有行）
# ---------------------------------------------------------------------------

EXEMPTIONS = [{"clause_code": "CS-R01", "reason": "本批次仅核非工作日口径，工作日查房频次豁免"}]


@pytest.fixture(scope="module")
def batch():
    catalog = load_catalog(rule_set="v1")
    parsed = read_records(SAMPLE)
    slots, _errors, _encoding = read_duty_slots(ROSTER)
    records = [r for r in parsed.records if (r.record_type or "").strip()]
    result = run_records(
        records,
        slots,
        catalog=catalog,
        ward_code="WARD01",
        period="2026-03",
        source_file=str(SAMPLE),
        exemptions=EXEMPTIONS,
    )
    inpatient_by_record = {r.record_id: r.inpatient_no for r in parsed.records}
    return result, inpatient_by_record


def _read_workbook_csv(path: pathlib.Path) -> tuple[list[dict], list[dict]]:
    """读回底稿 csv → (正常分区行, 豁免分区行)；分区注释行用于切分。"""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.reader(handle))
    header, body = rows[0], rows[1:]
    assert header == list(WORKBOOK_COLUMNS)
    split_at = [i for i, row in enumerate(body) if row and row[0] == EXEMPT_PARTITION_MARKER]
    assert len(split_at) <= 1
    if split_at:
        normal = body[: split_at[0]]
        exempt = body[split_at[0] + 1 :]
    else:
        normal, exempt = body, []
    to_dicts = lambda part: [dict(zip(header, row)) for row in part]
    return to_dicts(normal), to_dicts(exempt)


# ---------------------------------------------------------------------------
# 行数与分区
# ---------------------------------------------------------------------------


def test_export_row_counts_match_verdict_rows(batch, tmp_path):
    """导出行数 == 判定行数（豁免分区另计）。"""
    result, inpatient_map = batch
    rows = result.verdict_rows
    normal, exempt = split_exempt(rows)

    csv_path = tmp_path / "核查底稿.csv"
    csv_result = write_workbook_csv(csv_path, rows, result.compliance,
                                    inpatient_by_record=inpatient_map)
    assert csv_result.normal_rows == len(normal)
    assert csv_result.exempt_rows == len(exempt)
    assert csv_result.total_rows == len(rows)

    xlsx_path = tmp_path / "核查底稿.xlsx"
    xlsx_result = write_workbook_xlsx(xlsx_path, rows, result.compliance,
                                      inpatient_by_record=inpatient_map)
    assert xlsx_result.normal_rows == len(normal)
    assert xlsx_result.exempt_rows == len(exempt)

    # csv 读回：正常分区行数 + 豁免分区行数 == 判定行数
    read_normal, read_exempt = _read_workbook_csv(csv_path)
    assert len(read_normal) == len(normal)
    assert len(read_exempt) == len(exempt)
    assert exempt and len(read_exempt) == len(exempt)  # 本 fixture 必有豁免行


def test_exempt_partition_separate_with_reason(batch, tmp_path):
    """豁免行独立分区并注明理由；不计入达成率分子。"""
    result, inpatient_map = batch
    csv_path = tmp_path / "核查底稿.csv"
    write_workbook_csv(csv_path, result.verdict_rows, result.compliance,
                       inpatient_by_record=inpatient_map)
    _normal, exempt_rows = _read_workbook_csv(csv_path)
    assert exempt_rows, "豁免分区应有行"
    for row in exempt_rows:
        assert row["结论"] == VERDICT_EXEMPT
        assert row["豁免理由"]  # 理由已回填
        assert "本批次仅核非工作日口径" in row["豁免理由"]

    # xlsx：豁免行在单独 sheet「本期豁免」
    xlsx_path = tmp_path / "核查底稿.xlsx"
    write_workbook_xlsx(xlsx_path, result.verdict_rows, result.compliance,
                        inpatient_by_record=inpatient_map)
    from openpyxl import load_workbook

    workbook = load_workbook(xlsx_path)
    assert "本期豁免" in workbook.sheetnames
    sheet = workbook["本期豁免"]
    assert sheet.max_row - 1 == len(exempt_rows)
    main_sheet = workbook["核查底稿"]
    main_conclusions = [main_sheet.cell(row=r, column=WORKBOOK_COLUMNS.index("结论") + 1).value
                        for r in range(2, main_sheet.max_row + 1)]
    assert VERDICT_EXEMPT not in main_conclusions  # 主 sheet 不混入豁免行

    # 达成率口径：豁免条款（CS-R01）的 rate 不含豁免行（分母只计已判定）
    rate_stat = result.compliance.get("CS-R01", {})
    assert rate_stat.get(VERDICT_EXEMPT, 0) > 0
    assert rate_stat["decided"] == rate_stat[VERDICT_PASS] + rate_stat[VERDICT_FAIL]


# ---------------------------------------------------------------------------
# 行级可回指 + 逐字段一致
# ---------------------------------------------------------------------------


def test_every_exported_row_points_back_to_source(batch, tmp_path):
    """每行带证据行号 + 记录编号 + 来源文件，行号回指源文件真实行。"""
    result, inpatient_map = batch
    csv_path = tmp_path / "核查底稿.csv"
    write_workbook_csv(csv_path, result.verdict_rows, result.compliance,
                       inpatient_by_record=inpatient_map)
    normal, exempt = _read_workbook_csv(csv_path)

    sample_lines = SAMPLE.read_bytes().decode("gb18030").splitlines()
    roster_lines = ROSTER.read_bytes().decode("utf-8").splitlines()
    checked = 0
    for row in normal + exempt:
        assert row["来源文件"], "导出行缺来源文件"
        assert row["证据行号"], "导出行缺证据行号（无法回指）"
        source_lines = sample_lines if "ward_round_export" in row["来源文件"] else roster_lines
        for line_no_text in row["证据行号"].split(";"):
            line_no = int(line_no_text)
            assert 1 <= line_no <= len(source_lines)
            assert source_lines[line_no - 1].strip()
            checked += 1
        # 记录编号 / 对象定位键：有记录证据的行必带（排班合成证据行为空属正常；
        # 聚合组的 subject_id 是组键形态，也是合法回指键）
    locator_rows = [row for row in normal + exempt if row["记录编号"]]
    assert locator_rows, "导出应有带定位键（record_id / subject_id）的行"
    assert checked >= 10


def test_exported_values_match_verdict_rows_field_by_field(batch, tmp_path):
    """导出 csv 每行字段 == VerdictRow 对应字段（含确认人 / 确认时间列）。"""
    result, inpatient_map = batch
    # 用真实判定行构造一条确认记录（取第一条有日期的 CS-R02 行）
    target = next(
        row for row in result.verdict_rows
        if row.clause_code == "CS-R02" and row.day is not None
    )
    confirmations = {
        (target.clause_code, target.ward_code, target.staff_id, target.day.isoformat()):
            ("科主任-测试", "2026-03-31T00:00:00Z")
    }
    csv_path = tmp_path / "核查底稿.csv"
    write_workbook_csv(csv_path, result.verdict_rows, result.compliance,
                       confirmations=confirmations, inpatient_by_record=inpatient_map)
    normal, exempt = _read_workbook_csv(csv_path)

    ordered = normal + exempt  # csv 顺序：正常分区在前、豁免分区在后
    verdicts_normal, verdicts_exempt = split_exempt(result.verdict_rows)
    assert len(ordered) == len(verdicts_normal) + len(verdicts_exempt)

    target_key = (target.clause_code, target.ward_code, target.staff_id, target.day.isoformat())
    for row, verdict in zip(ordered, verdicts_normal + verdicts_exempt):
        assert row["条款号"] == verdict.clause_code
        assert row["依据文号"] == verdict.basis_no
        assert row["依据条款"] == verdict.basis_clause
        assert row["依据条文摘要"] == verdict.basis_text
        assert row["病区编码"] == verdict.ward_code
        assert row["医师工号"] == verdict.staff_id
        assert row["医师姓名"] == verdict.staff_name
        assert row["日期"] == ("" if verdict.day is None else verdict.day.isoformat())
        assert row["结论"] == verdict.verdict
        assert row["原因码"] == verdict.reason_code
        assert row["观察次数"] == ("" if verdict.observed_count is None else str(verdict.observed_count))
        assert row["可否自动整改"] == verdict.fixability
        assert row["证据行号"] == verdict.evidence_line_no
        assert row["证据原文"] == verdict.evidence_text
        assert row["判定路径"] == " → ".join(verdict.decision_path)
        assert row["规则集版本"] == verdict.rule_set_version
        assert row["来源文件"] == verdict.source_file
        assert row["分母口径说明"] == (verdict.denominator_note or DENOMINATOR_NOTE)
        # 确认人 / 确认时间：命中映射的行落确认记录，其余为空
        day = "" if verdict.day is None else verdict.day.isoformat()
        key = (verdict.clause_code, verdict.ward_code, verdict.staff_id, day)
        if key == target_key:
            assert row["确认人"] == "科主任-测试"
            assert row["确认时间"] == "2026-03-31T00:00:00Z"
        else:
            assert row["确认人"] == "" and row["确认时间"] == ""


# ---------------------------------------------------------------------------
# xlsx 可读回且列齐
# ---------------------------------------------------------------------------


def test_xlsx_readable_with_full_columns(batch, tmp_path):
    result, inpatient_map = batch
    xlsx_path = tmp_path / "核查底稿.xlsx"
    write_workbook_xlsx(xlsx_path, result.verdict_rows, result.compliance,
                        inpatient_by_record=inpatient_map)
    from openpyxl import load_workbook

    workbook = load_workbook(xlsx_path)
    sheet = workbook["核查底稿"]
    header = [cell.value for cell in sheet[1]]
    assert header == list(WORKBOOK_COLUMNS)
    # 任务要求的列全部在
    for required in ("条款号", "结论", "依据条文", "证据行", "算子参数", "规则集版本",
                     "确认人", "确认时间", "判定路径", "豁免理由"):
        assert any(required in column for column in header), f"xlsx 缺列：{required}"
    # 粘性表头（冻结首行）
    assert sheet.freeze_panes == "A2"
    assert sheet.max_row - 1 == len(result.verdict_rows) - sum(
        1 for row in result.verdict_rows if row.verdict == VERDICT_EXEMPT
    )


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------


def test_mask_inpatient_no_rule():
    assert mask_inpatient_no("IP2026030001") == "脱敏样例-0001"
    assert mask_inpatient_no("") == ""
    assert mask_inpatient_no(None) == ""
    # 已是占位的不重复掩码
    assert mask_inpatient_no("脱敏样例-0401") == "脱敏样例-0401"


def test_export_contains_no_identifiable_inpatient_numbers(batch, tmp_path):
    """导出物不含可识别患者明细：住院号一律掩码。"""
    result, inpatient_map = batch
    csv_path = tmp_path / "核查底稿.csv"
    write_workbook_csv(csv_path, result.verdict_rows, result.compliance,
                       inpatient_by_record=inpatient_map)
    text = csv_path.read_text(encoding="utf-8-sig")
    raw_numbers = {value for value in inpatient_map.values() if value}
    assert raw_numbers, "fixture 应有住院号"
    for raw in raw_numbers:
        assert raw not in text, f"导出物泄漏原始住院号：{raw}"
    # 掩码占位存在（有记录证据的行）
    assert "脱敏样例-" in text
    normal, _exempt = _read_workbook_csv(csv_path)
    masked_cells = [row["住院号（脱敏）"] for row in normal if row["住院号（脱敏）"]]
    assert masked_cells
    for cell in masked_cells:
        assert cell.startswith("脱敏样例-") and len(cell) == len("脱敏样例-") + 4


# ---------------------------------------------------------------------------
# write_verdicts_csv_ext 收敛（check 产物不变）
# ---------------------------------------------------------------------------


def test_csv_ext_converged_into_reporting():
    """cli 的 write_verdicts_csv_ext 已收敛进 reporting/export.py，cli 不再私有实现。"""
    from core_system_check import cli

    assert cli.write_verdicts_csv_ext is export_mod.write_verdicts_csv_ext
    assert not hasattr(export_mod, "_threshold_cell_cli_legacy")  # 无遗留旁路
    assert VERDICT_COLUMNS_EXT == tuple(VERDICT_COLUMNS) + ("分母口径说明",)


def test_csv_ext_handles_reject_rows(tmp_path):
    """拒判行（条款号空、日期 None）也能落盘（收敛后行为与原 cli 版一致）。"""
    reject = VerdictRow(
        clause_code="",
        basis_doc="",
        basis_no="",
        basis_clause="",
        basis_text="",
        ward_code="WARD01",
        staff_id="",
        staff_name="",
        day=None,
        is_workday=None,
        verdict="待人工",
        reason_code="E_RECORD_UNATTRIBUTABLE",
        observed_count=None,
        threshold=None,
        fixability="manual",
        rule_set_version="v1",
        source_file=str(SAMPLE),
    )
    path = tmp_path / "verdicts.csv"
    write_verdicts_csv_ext(path, [reject], {})
    rows = list(csv.reader(path.open(encoding="utf-8-sig")))
    assert rows[0] == list(VERDICT_COLUMNS_EXT)
    assert rows[1][0] == ""  # 条款号空
    assert rows[1][VERDICT_COLUMNS_EXT.index("日期")] == ""
    assert rows[1][VERDICT_COLUMNS_EXT.index("分母口径说明")] == DENOMINATOR_NOTE


def test_export_source_has_no_bare_hex_colors():
    """导出模块源码无裸色值（xlsx 表头色值运行时取自设计令牌）。"""
    source = pathlib.Path(export_mod.__file__).read_text(encoding="utf-8")
    assert not HEX_RE.findall(source), f"export.py 出现裸色值：{HEX_RE.findall(source)}"