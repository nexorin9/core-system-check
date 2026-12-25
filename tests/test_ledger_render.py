"""判定表数据模型与证据行渲染测试（任务 40 · M-F 证据与产出）。

守四件事：

* 每行可回指原始记录（record_id + source_file + line_no），且证据行号与源文件
  行号一致 —— 用 ``tests/samples/ward_round_export.csv`` 真跑判定流水线，
  判定行证据行号 → 源文件该行存在且含证据文本；
* 徽标四态齐全且各带 icon 与语义令牌（令牌名必须能在 tokens.json 里找到）；
* 渲染代码无裸色值、无 emoji（源码扫描）；
* 模型接口可直接喂 QAbstractTableModel：列序 / 单元格文本 / 角色（对齐 / 等宽 /
  徽标令牌名）查询。
"""

from __future__ import annotations

import pathlib
import re

import pytest

from core_system_check.adapters.file_drop import read_duty_slots, read_records
from core_system_check.clauses.catalog import load_catalog
from core_system_check.engine.pipeline import run_records
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    EvidenceRef,
    VerdictRow,
)
from core_system_check.reporting import ledger as ledger_mod
from core_system_check.reporting.ledger import (
    EVIDENCE_TRUNCATE_LIMIT,
    LEDGER_COLUMNS,
    VERDICT_BADGES,
    VerdictLedger,
    badge_for,
    evidence_lines_of,
    format_evidence_cell,
    render_evidence,
    truncate_text,
)
from core_system_check.ui import theme

ROOT = pathlib.Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests" / "samples" / "ward_round_export.csv"
ROSTER = ROOT / "tests" / "samples" / "ward_duty_roster.csv"
LEDGER_SOURCE = ROOT / "src" / "core_system_check" / "reporting" / "ledger.py"

# 与 test_theme_tokens.py 同口径的扫描正则
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)
HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")


# ---------------------------------------------------------------------------
# fixture：真跑样例批次的判定流水线
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pipeline_rows() -> list[VerdictRow]:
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
    )
    return result.verdict_rows


def _row(
    clause_code: str = "CS-R01",
    verdict: str = VERDICT_PASS,
    fixability: str = "manual",
    evidence: tuple = (),
    observed_count=None,
    threshold=None,
) -> VerdictRow:
    return VerdictRow(
        clause_code=clause_code,
        basis_doc="d",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        basis_text="工作日每天至少查房2次",
        ward_code="WARD01",
        staff_id="10023",
        staff_name="张伟",
        day=None,
        is_workday=True,
        verdict=verdict,
        reason_code="R01",
        observed_count=observed_count,
        threshold=threshold if threshold is not None else 2,
        fixability=fixability,
        rule_set_version="v1",
        source_file=str(SAMPLE),
        evidence=evidence,
    )


# ---------------------------------------------------------------------------
# 回指原始记录（真跑样例）
# ---------------------------------------------------------------------------


def test_every_row_points_back_to_source_record(pipeline_rows):
    """每行证据带 source_file + line_no；记录证据必带 record_id，能定位回原始记录。"""
    with_evidence = [row for row in pipeline_rows if row.evidence]
    assert with_evidence, "样例批次应产出带证据的判定行"
    for row in with_evidence:
        for ref in row.evidence:
            assert ref.source_file in (str(SAMPLE), str(ROSTER)), (
                f"证据来源文件不明：{ref.source_file}"
            )
            assert 1 <= ref.line_no <= 10**6
            if ref.source_file == str(SAMPLE):
                # 记录证据必带定位键 record_id（排班证据是合成提示，无记录编号）
                assert ref.record_id, f"记录证据缺 record_id：{row.clause_code}"


def test_evidence_line_no_matches_source_file(pipeline_rows):
    """证据行号与源文件行号一致：源文件该行存在；记录证据的文本能在该行找到。"""
    sample_lines = SAMPLE.read_bytes().decode("gb18030").splitlines()
    roster_lines = ROSTER.read_bytes().decode("utf-8").splitlines()
    checked = 0
    for row in pipeline_rows:
        for ref in row.evidence:
            if ref.source_file == str(SAMPLE):
                lines = sample_lines
            else:
                lines = roster_lines
            assert 1 <= ref.line_no <= len(lines), (
                f"证据行号 {ref.line_no} 超出源文件行数 {len(lines)}"
            )
            line_text = lines[ref.line_no - 1]
            assert line_text.strip(), f"第 {ref.line_no} 行为空，证据无法回指"
            if ref.source_file == str(SAMPLE):
                # 记录证据：正文就在源文件那一行（合并单元格行的正文也在本行）
                assert ref.text in line_text or line_text in ref.text or ref.text[:20] in line_text
            checked += 1
    assert checked >= 10


def test_record_id_roundtrip(pipeline_rows):
    """证据行渲染后 record_id / 行号原样保留（回指键不丢）。"""
    for row in pipeline_rows:
        for line in evidence_lines_of(row):
            refs = [r for r in row.evidence if r.line_no == line.line_no]
            assert refs and refs[0].record_id == line.record_id
            assert refs[0].text == line.full_text


# ---------------------------------------------------------------------------
# 证据行截断 / 展开
# ---------------------------------------------------------------------------


def test_truncate_and_expand_two_states():
    short = "查房记录：短文本。"
    display, truncated = truncate_text(short)
    assert display == short and truncated is False

    long_text = "长" * (EVIDENCE_TRUNCATE_LIMIT + 50)
    display, truncated = truncate_text(long_text)
    assert truncated is True
    assert display.endswith("…")
    assert len(display) == EVIDENCE_TRUNCATE_LIMIT + 1

    ref = EvidenceRef(source_file="f.csv", line_no=3, text=long_text, record_id="RD1")
    trunc = render_evidence(ref, state="truncated")
    full = render_evidence(ref, state="full")
    assert trunc.truncated and len(trunc.display_text) < len(full.full_text)
    assert not full.truncated and full.display_text == long_text
    assert trunc.locator == "行3 · RD1"
    assert trunc.font_token == "font.mono"

    with pytest.raises(ValueError):
        render_evidence(ref, state="bogus")


def test_evidence_cell_truncates_long_text():
    long_text = "危急值处置登记：" + "内容" * 200
    row = _row(evidence=(EvidenceRef(str(SAMPLE), 5, long_text, "RD20260302001"),))
    cell = format_evidence_cell(evidence_lines_of(row))
    assert "…" in cell
    assert long_text not in cell  # 截断态不含全文
    assert len(cell) < len(long_text)


# ---------------------------------------------------------------------------
# 徽标四态
# ---------------------------------------------------------------------------


def test_badge_four_states_complete_with_icon_and_tokens():
    """达标 / 不达标 / 待人工 / 本期豁免四态齐全，各带 icon 与语义令牌。"""
    assert set(VERDICT_BADGES) == {VERDICT_PASS, VERDICT_FAIL, VERDICT_PENDING, VERDICT_EXEMPT}
    tokens = theme.load_tokens()
    expected_icon = {
        VERDICT_PASS: "pass",
        VERDICT_FAIL: "fail",
        VERDICT_PENDING: "manual",
        VERDICT_EXEMPT: "info",
    }
    for verdict, badge in VERDICT_BADGES.items():
        assert badge.text == verdict
        assert badge.icon_name == expected_icon[verdict]
        assert badge.border_width_px == 2  # 左边框 2px（三重编码）
        # 浅底深字：bg 令牌必须是 -bg 浅色档，fg / border 用语义色令牌
        assert badge.bg_token.endswith("-bg")
        assert badge.fg_token != badge.bg_token
        # 令牌名必须真实存在于 tokens.json（渲染代码无裸色值的前提）
        for token_name in (badge.fg_token, badge.bg_token, badge.border_token):
            assert token_name in tokens, f"徽标引用了不存在的令牌：{token_name}"
        # 图标是现有 SVG 名（assets/icons 下存在），不是 emoji
        assert theme.icon_path(badge.icon_name, 16).exists()


def test_badge_for_unknown_verdict_raises():
    with pytest.raises(ValueError):
        badge_for("大概达标")


# ---------------------------------------------------------------------------
# 判定表模型接口（喂 QAbstractTableModel）
# ---------------------------------------------------------------------------


def test_ledger_columns_and_alignment(pipeline_rows):
    """列序含任务要求的六列；数值列右对齐 + 等宽 + tabular-nums。"""
    keys = [c.key for c in LEDGER_COLUMNS]
    for required in ("clause_code", "verdict_badge", "basis_summary", "evidence", "fixability", "decision_path"):
        assert required in keys
    numeric = next(c for c in LEDGER_COLUMNS if c.key == "observed_count")
    assert numeric.align == "right"
    assert numeric.font_token == "font.mono"
    assert numeric.tabular_nums is True
    # 条款号 / 证据行也走等宽令牌
    assert next(c for c in LEDGER_COLUMNS if c.key == "clause_code").font_token == "font.mono"
    assert next(c for c in LEDGER_COLUMNS if c.key == "evidence").font_token == "font.mono"


def test_ledger_cell_and_role_queries():
    rows = [
        _row(verdict=VERDICT_FAIL, observed_count=1, fixability="manual"),
        _row(clause_code="CS-R12", verdict=VERDICT_EXEMPT, observed_count=3, fixability="auto"),
        _row(clause_code="CS-R14", verdict=VERDICT_PENDING, observed_count=None, fixability="manual"),
    ]
    model = VerdictLedger(rows)
    assert model.row_count == 3
    assert model.column_count == len(LEDGER_COLUMNS)
    assert model.header(0) == "条款号"
    assert model.header("verdict_badge") == "结论徽标"

    assert model.cell(0, "clause_code") == "CS-R01"
    assert model.cell(0, "observed_count") == "1"
    assert model.cell(2, "observed_count") == ""  # None → 空
    assert model.cell(1, "verdict_badge") == VERDICT_EXEMPT
    assert model.cell(0, "fixability") == "需人工整改"
    assert "国卫医发〔2018〕8号" in model.cell(0, "basis_summary")

    # 角色查询：对齐 / 字体令牌 / tabular / 徽标（只给令牌名）
    assert model.qt_value(0, "observed_count", "alignment") == "right"
    assert model.qt_value(0, "clause_code", "alignment") == "left"
    assert model.qt_value(0, "evidence", "font_token") == "font.mono"
    assert model.qt_value(0, "observed_count", "tabular_nums") is True
    badge = model.qt_value(1, "verdict_badge", "badge")
    assert badge.icon_name == "info" and badge.fg_token == "color.info"
    assert model.qt_value(0, "clause_code", "badge") is None
    with pytest.raises(ValueError):
        model.qt_value(0, 0, "bogus")
    with pytest.raises(KeyError):
        model.column_index("nope")


# ---------------------------------------------------------------------------
# 源码扫描：无裸色值、无 emoji
# ---------------------------------------------------------------------------


def test_ledger_source_has_no_bare_colors_or_emoji():
    source = LEDGER_SOURCE.read_text(encoding="utf-8")
    assert not HEX_RE.findall(source), f"ledger.py 出现裸色值：{HEX_RE.findall(source)}"
    assert not EMOJI_RE.findall(source), "ledger.py 出现 emoji"


def test_ledger_module_does_not_import_qt():
    """模型层不 import Qt / PySide6 —— 令牌名到控件属性的映射在界面侧。"""
    source = LEDGER_SOURCE.read_text(encoding="utf-8")
    assert "PySide6" not in source
    assert "import QtWidgets" not in source
    assert "QtCore" not in source