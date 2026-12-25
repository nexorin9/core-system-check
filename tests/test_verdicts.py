"""任务 32：判定行模型扩展与条款级达成率口径的可复核断言。

覆盖：全部可判定时达成率 = 达标/已判定；存在不可判定与豁免时两者不进分母
（混合用例断言 rate 与计数）；四项计数（达标+不达标+待人工+豁免）与判定行条数一致；
分母口径说明字段随判定行落库（导出 / 序列化含该字段）。
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import replace

from core_system_check.engine.verdicts import (
    DENOMINATOR_NOTE,
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    EvidenceRef,
    VerdictRow,
    compliance_by_clause,
)


def _row(clause_code: str, verdict: str, reason_code: str = "", **over) -> VerdictRow:
    base = dict(
        clause_code=clause_code,
        basis_doc="domain/corpus/records/core_systems_18.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        basis_text="工作日每天至少查房2次",
        ward_code="WARD01",
        staff_id="10023",
        staff_name="张伟",
        day=dt.date(2026, 3, 2),
        is_workday=True,
        verdict=verdict,
        reason_code=reason_code,
        observed_count=2,
        threshold=2,
        fixability="manual",
        rule_set_version="v1-test",
        source_file="f.csv",
        evidence=(EvidenceRef("f.csv", 3, "查房记录", "R-1"),),
        operator_params={"group": "WARD01/10023/2026-03-02"},
        decision_path=("解析", "实体绑定", "规则"),
    )
    base.update(over)
    return VerdictRow(**base)


# ---------------------------------------------------------------------------
# 达成率口径：分母只计已判定
# ---------------------------------------------------------------------------


def test_all_decided_rate_equals_pass_over_decided():
    """全部可判定时：达成率 = 达标数 / 已判定数。"""
    rows = [
        _row("CS-R01", VERDICT_PASS),
        _row("CS-R01", VERDICT_PASS, staff_id="10024"),
        _row("CS-R01", VERDICT_FAIL, "E_BELOW_THRESHOLD", staff_id="10025"),
    ]
    stat = compliance_by_clause(rows)["CS-R01"]
    assert stat[VERDICT_PASS] == 2
    assert stat[VERDICT_FAIL] == 1
    assert stat[VERDICT_PENDING] == 0
    assert stat[VERDICT_EXEMPT] == 0
    assert stat["decided"] == 3
    assert stat["rate"] == round(2 / 3, 4)


def test_mixed_pending_and_exempt_excluded_from_denominator():
    """存在不可判定与豁免时：两者单列、不进分母（混合用例）。"""
    rows = [
        _row("CS-R01", VERDICT_PASS),
        _row("CS-R01", VERDICT_FAIL, "E_BELOW_THRESHOLD"),
        _row("CS-R01", VERDICT_PENDING, "E_ROSTER_MISSING"),
        _row("CS-R01", VERDICT_PENDING, "E_SEMANTIC_PENDING"),
        _row("CS-R01", VERDICT_EXEMPT),
        _row("CS-R01", VERDICT_EXEMPT, staff_id="10024"),
    ]
    stat = compliance_by_clause(rows)["CS-R01"]
    assert stat[VERDICT_PASS] == 1
    assert stat[VERDICT_FAIL] == 1
    assert stat[VERDICT_PENDING] == 2
    assert stat[VERDICT_EXEMPT] == 2
    # 分母只计已判定 = 达标 + 不达标 = 2；待人工与豁免都不进。
    assert stat["decided"] == 2
    assert stat["rate"] == 0.5


def test_counts_sum_equals_row_count():
    """四项计数（达标+不达标+待人工+豁免）与判定行条数一致。"""
    rows = [
        _row("CS-R01", VERDICT_PASS),
        _row("CS-R01", VERDICT_FAIL, "E_BELOW_THRESHOLD"),
        _row("CS-R02", VERDICT_PENDING, "E_ROSTER_MISSING"),
        _row("CS-R02", VERDICT_EXEMPT),
        _row("CS-R03", VERDICT_PASS, staff_id="10024"),
    ]
    stat = compliance_by_clause(rows)
    total_rows = len(rows)
    total_counted = sum(
        item[VERDICT_PASS] + item[VERDICT_FAIL] + item[VERDICT_PENDING] + item[VERDICT_EXEMPT]
        for item in stat.values()
    )
    assert total_counted == total_rows
    # 各条款内部也一致。
    for code, item in stat.items():
        assert item[VERDICT_PASS] + item[VERDICT_FAIL] + item[VERDICT_PENDING] + item[VERDICT_EXEMPT] == sum(
            1 for row in rows if row.clause_code == code
        )


def test_empty_rows_empty_result():
    assert compliance_by_clause([]) == {}


def test_all_pending_rate_zero_not_fake():
    """全待人工条款：分母 0 → 达成率 0.0（不伪装成有判定）。"""
    rows = [_row("CS-R14", VERDICT_PENDING, "E_SEMANTIC_UNAVAILABLE")]
    stat = compliance_by_clause(rows)["CS-R14"]
    assert stat["decided"] == 0
    assert stat["rate"] == 0.0


# ---------------------------------------------------------------------------
# 口径说明字段随判定行落库
# ---------------------------------------------------------------------------


def test_denominator_note_default_on_row():
    """分母口径说明随判定行落库（缺省即标准口径文案）。"""
    row = _row("CS-R01", VERDICT_PASS)
    assert row.denominator_note == DENOMINATOR_NOTE
    assert "分母只计已判定" in row.denominator_note
    assert "待人工与本期豁免单列" in row.denominator_note


def test_denominator_note_serializable_with_row():
    """判定行序列化（JSON）含分母口径说明字段 —— 导出 / 台账回读可核对。"""
    row = _row("CS-R01", VERDICT_PASS)
    payload = json.loads(
        json.dumps(
            {
                "clause_code": row.clause_code,
                "verdict": row.verdict,
                "denominator_note": row.denominator_note,
                "decision_path": list(row.decision_path),
            },
            ensure_ascii=False,
        )
    )
    assert payload["denominator_note"] == DENOMINATOR_NOTE


def test_export_contains_denominator_note_column(tmp_path):
    """CLI 底稿导出含「分母口径说明」列（任务 32：导出含该字段）。"""
    from core_system_check.cli import write_verdicts_csv_ext

    rows = [
        _row("CS-R01", VERDICT_PASS),
        _row("CS-R01", VERDICT_PENDING, "E_ROSTER_MISSING"),
        _row("CS-R02", VERDICT_EXEMPT),
        # 拒判行：条款号空、日期可能为 None、阈值为 dict/None 也能落盘。
        replace(_row("", VERDICT_PENDING, "E_SOURCE_CONFLICT"), day=None, threshold={"amount": 24, "unit": "hour"}),
    ]
    rates = compliance_by_clause(rows)
    path = write_verdicts_csv_ext(tmp_path / "verdicts.csv", rows, rates)
    import csv as csv_mod

    with path.open(encoding="utf-8-sig", newline="") as handle:
        exported = list(csv_mod.DictReader(handle))
    assert "分母口径说明" in exported[0]
    assert all(item["分母口径说明"] == DENOMINATOR_NOTE for item in exported)
    # 阈值 dict 形态落盘为可读文本；拒判行达成率留空（不是条款行）。
    threshold_values = {item["阈值"] for item in exported}
    assert "24 hour" in threshold_values
    reject_row = [item for item in exported if item["条款号"] == ""][0]
    assert reject_row["条款达成率"] == ""
    assert reject_row["日期"] == ""


# ---------------------------------------------------------------------------
# 判定行扩展字段（subject / day 可空）
# ---------------------------------------------------------------------------


def test_verdict_row_subject_fields():
    """判定行带判定对象标识（record_id / operation_no），对拍与冲突清单可回指。"""
    row = _row("CS-R05", VERDICT_PASS, subject_id="OP-1", subject_type="operation")
    assert row.subject_id == "OP-1"
    assert row.subject_type == "operation"


def test_verdict_row_day_optional():
    """解析拒判行归不到自然日时 day 允许为 None（不伪造日期）。"""
    row = replace(_row("", VERDICT_PENDING, "E_RECORD_UNATTRIBUTABLE"), day=None)
    assert row.day is None
