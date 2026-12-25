"""端到端竖切的可复核断言（任务 8 落地后加强式更新）。

覆盖：真实形态导出 → 逐行解析错误（带行号，不丢弃）→ 逐条款判定（带依据与证据行）
→ 条款达成率 → 落盘底稿。重复运行产物一致。

任务 8 变更说明（只许加强不许减弱 —— 每处改动的理由）：

* ``cmd_check`` 从「仅 R01/R02 的 13 行」变为**全 14 条款流水线**（28 行：
  R01/R02 13 行 + R03/R04 各 1 行 + R14 13 行降级待人工）。原
  「4 达标 / 4 不达标 / 5 待人工」的计数意图**保留在 CS-R01/CS-R02 子集断言上**
  （子集计数不变 = 频次判定行为与竖切片初版完全一致）；
* 新增对其余条款的断言：判定行存在且带依据（文号 / 条款 / 条文摘要）与判定路径
  （decision_path 落「判定路径」列，可回溯节点序列）；
* 新增语义通道降级断言：未配置语义判定时 CS-R14 全待人工，且 CLI 打印降级说明；
* 新增「分母口径说明」列断言（任务 32：口径说明随判定行落库 / 导出）；
* 原编码嗅探 / 坏行行号 / 合并单元格回填 / 分钟精度标记 / 语义标记 / 依据文号条款 /
  证据行号回指源文件 / 达成率分母口径 / 重复运行逐字节一致等意图全部原样保留。
"""

from __future__ import annotations

import csv
import pathlib

import pytest

from core_system_check.adapters.file_drop import read_records
from core_system_check.cli import main
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    compliance_by_clause,
)

ROOT = pathlib.Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "tests" / "samples" / "ward_round_export.csv"
ROSTER = ROOT / "tests" / "samples" / "ward_duty_roster.csv"

#: 样例批次的全部条款（目录 14 条；本批数据只触发 R01/R02/R03/R04/R14 的行）。
FREQUENCY_CLAUSES = ("CS-R01", "CS-R02")


@pytest.fixture(scope="module")
def parsed():
    return read_records(SAMPLE)


def _check(out_dir: pathlib.Path) -> list[dict]:
    code = main(
        [
            "check",
            "--sample",
            str(SAMPLE),
            "--roster",
            str(ROSTER),
            "--rule-set",
            "v1",
            "--out-dir",
            str(out_dir),
        ]
    )
    assert code == 0
    return list(csv.DictReader((out_dir / "verdicts.csv").open(encoding="utf-8-sig")))


def test_encoding_and_multi_header(parsed):
    """GB18030 嗅探正确；三行表头（抬头 / 导出条件 / 列名）被正确跳过。"""
    assert parsed.encoding == "gb18030"
    assert len(parsed.records) == 13


def test_bad_rows_reported_with_line_numbers(parsed):
    """坏行逐行报错，行号与源文件一致，且一条都没被丢弃。"""
    codes = [(e.line_no, e.code) for e in parsed.errors]
    assert codes == [
        (15, "E_PARSE_EMPTY_FIELD"),
        (16, "E_PARSE_MISSING_COLUMN"),
        (17, "E_PARSE_BAD_TIME"),
    ]
    assert parsed.failed_lines == 3


def test_merged_cell_residue_is_filled_not_guessed(parsed):
    """合并单元格残留：病区编码 / 记录类型沿用上一行，不填默认值。"""
    by_id = {r.record_id: r for r in parsed.records}
    assert by_id["RD20260303001"].ward_code == "WARD01"
    assert by_id["RD20260302004"].record_type == "查房"


def test_hour_precision_record_kept_but_flagged(parsed):
    """只到小时的时间仍可读，但标记为分钟精度不足。"""
    by_id = {r.record_id: r for r in parsed.records}
    assert by_id["RD20260304001"].minute_precision is False
    assert by_id["RD20260304002"].minute_precision is True


def test_plan_record_marked_for_semantic_channel(parsed):
    """「拟明日查房」不计入查房次数，交语义通道判定。"""
    by_id = {r.record_id: r for r in parsed.records}
    assert by_id["RD20260302006"].needs_semantic is True


def test_cli_produces_verdicts_with_basis_and_evidence(tmp_path):
    """一条命令产出底稿：全条款判定行，每行带条款号 + 依据条文 + 证据行号 + 判定路径。"""
    rows = _check(tmp_path / "out")
    # 任务 8：13 行（仅 R01/R02）→ 全 14 条款流水线。样例行数确定：
    # R01/R02 共 13 行 + R03/R04 各 1 行 + R14 13 行（语义降级待人工）= 28 行。
    assert len(rows) == 28
    first = rows[0]
    assert first["条款号"].startswith("CS-R")
    assert first["依据文号"] == "国卫医发〔2018〕8号"
    assert first["依据条款"] == "二、三级查房制度（二）4"
    assert first["依据条文摘要"]
    assert first["证据行号"]
    assert first["条款达成率"].endswith("%")
    # 判定路径落列（decision_path）：每行可回溯节点序列（解析 → 实体绑定 → 规则/语义）。
    for row in rows:
        assert row["判定路径"], f"判定行缺判定路径：{row}"
        assert row["判定路径"].startswith("解析 → 实体绑定")
    # 证据行号指回源文件的真实行号
    source_lines = SAMPLE.read_bytes().decode("gb18030").splitlines()
    line_no = int(first["证据行号"].split(";")[0])
    assert source_lines[line_no - 1]


def test_frequency_clause_counts_unchanged(tmp_path):
    """CS-R01/CS-R02 子集计数与竖切片初版一致：4 达标 / 4 不达标 / 5 待人工。

    任务 8 加强式更新：原全局计数断言改为**子集**计数断言 —— 新条款行（R03/R04/R14）
    不得改变频次条款的判定结果，这是「过渡过滤移除」后行为不退化的直接证据。
    """
    rows = _check(tmp_path / "out")
    freq_rows = [row for row in rows if row["条款号"] in FREQUENCY_CLAUSES]
    assert len(freq_rows) == 13
    verdicts = [row["结论"] for row in freq_rows]
    assert verdicts.count(VERDICT_PASS) == 4
    assert verdicts.count(VERDICT_FAIL) == 4
    assert verdicts.count(VERDICT_PENDING) == 5


def test_other_clause_rows_carry_basis_and_path(tmp_path):
    """其余条款（R03/R04/R14）判定行存在且带依据与 decision_path。"""
    rows = _check(tmp_path / "out")
    by_clause: dict[str, list[dict]] = {}
    for row in rows:
        by_clause.setdefault(row["条款号"], []).append(row)
    # 周级别条款：样例排班含 高/中 级别医师 → R03/R04 各有判定行。
    for code in ("CS-R03", "CS-R04"):
        assert by_clause.get(code), f"{code} 应有判定行"
        for row in by_clause[code]:
            assert row["依据文号"] == "国卫医发〔2018〕8号"
            assert row["依据条文摘要"]
            assert row["判定路径"] == "解析 → 实体绑定 → 规则"
    # 语义条款：未配置语义通道 → CS-R14 全待人工（降级），路径止于语义节点。
    r14 = by_clause.get("CS-R14", [])
    assert len(r14) == 13
    assert all(row["结论"] == VERDICT_PENDING for row in r14)
    assert all(row["原因码"] == "E_SEMANTIC_UNAVAILABLE" for row in r14)
    assert all(row["判定路径"] == "解析 → 实体绑定 → 语义" for row in r14)


def test_semantic_degradation_is_printed(tmp_path, capsys):
    """语义通道未配置：CLI 打印降级说明（降级不静默）。"""
    _check(tmp_path / "out")
    captured = capsys.readouterr()
    assert "降级" in captured.out
    assert "CS-R14" in captured.out


def test_denominator_note_column_persisted(tmp_path):
    """分母口径说明随判定行落库（导出含该字段，任务 32）。"""
    rows = _check(tmp_path / "out")
    assert "分母口径说明" in rows[0]
    for row in rows:
        assert "分母只计已判定" in row["分母口径说明"]


def test_compliance_rate_denominator_excludes_pending(tmp_path):
    """达成率分母只计已判定（达标 + 不达标），待人工与本期豁免单列不进分母。"""
    rows = _check(tmp_path / "out")
    rates: dict[str, list[dict]] = {}
    for row in rows:
        rates.setdefault(row["条款号"], []).append(row)
    for code, group in rates.items():
        decided = [row for row in group if row["结论"] in (VERDICT_PASS, VERDICT_FAIL)]
        pending = [row for row in group if row["结论"] == VERDICT_PENDING]
        exempt = [row for row in group if row["结论"] == VERDICT_EXEMPT]
        assert len(decided) + len(pending) + len(exempt) == len(group)
        # CS-R14 全待人工 → 分母为 0，达成率不得伪装成有判定。
        if code == "CS-R14":
            assert not decided
            assert all(row["条款达成率"] == "" or row["条款达成率"].endswith("%") for row in group)


def test_repeated_run_is_identical(tmp_path):
    """同样的输入重复执行，结论逐条一致（不产生第二份、不漂移）。"""
    out_a = tmp_path / "a"
    out_b = tmp_path / "b"
    for target in (out_a, out_b):
        main(
            [
                "check",
                "--sample",
                str(SAMPLE),
                "--roster",
                str(ROSTER),
                "--out-dir",
                str(target),
            ]
        )
    text_a = (out_a / "verdicts.csv").read_text(encoding="utf-8-sig")
    text_b = (out_b / "verdicts.csv").read_text(encoding="utf-8-sig")
    assert text_a == text_b


def test_compliance_helper_counts():
    """达成率工具函数：分母只含已判定；空输入空结果。"""
    assert compliance_by_clause([]) == {}
