"""条款级统计测试（任务 42 · M-F 证据与产出）。

覆盖：四类统计的正常与异常输入（空集 / 单批次 / 多病区多期间 / 跨年）；
版本不一致拒绝出比较结果；条款空白清单找出零覆盖条款；豁免不计入分子；
从仓储读批次切片。
"""

from __future__ import annotations

import sqlite3

import pytest

from core_system_check.engine.statistics import (
    DEFAULT_CONSECUTIVE_PERIODS,
    BatchSlice,
    compute_statistics,
    consecutive_fail_wards,
    load_batches_from_repo,
)
from core_system_check.engine.verdicts import (
    DENOMINATOR_NOTE,
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    VerdictRow,
)
from core_system_check.store.db import init_db
from core_system_check.store.repo import (
    BatchRepository,
    VerdictRepository,
    batch_ref_of,
)

ALL_CODES = tuple(f"CS-R{i:02d}" for i in range(1, 15))  # 目录 14 条


def _row(
    clause_code: str,
    verdict: str,
    ward_code: str = "WARD01",
    staff_id: str = "10023",
    fixability: str = "manual",
    operator_params: dict | None = None,
) -> VerdictRow:
    return VerdictRow(
        clause_code=clause_code,
        basis_doc="d",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        basis_text="工作日每天至少查房2次",
        ward_code=ward_code,
        staff_id=staff_id,
        staff_name="张伟",
        day=None,
        is_workday=True,
        verdict=verdict,
        reason_code="R01",
        observed_count=1,
        threshold=2,
        fixability=fixability,
        rule_set_version="v1",
        source_file="tests/samples/ward_round_export.csv",
        operator_params=operator_params or {},
    )


def _batch(ward: str, period: str, rows: list[VerdictRow], rule_set: str = "v1") -> BatchSlice:
    return BatchSlice(ward_code=ward, period=period, rule_set_version=rule_set, rows=tuple(rows))


# ---------------------------------------------------------------------------
# 正常输入：多病区多期间
# ---------------------------------------------------------------------------


def test_ranking_orders_by_fail_count_then_rate():
    """排行：不达标计数降序；最常被违反的条款在前。"""
    batches = [
        _batch("WARD01", "2026-03", [
            _row("CS-R01", VERDICT_FAIL),
            _row("CS-R01", VERDICT_FAIL, staff_id="10024"),
            _row("CS-R02", VERDICT_PASS),
            _row("CS-R02", VERDICT_FAIL),
        ]),
        _batch("WARD02", "2026-03", [
            _row("CS-R01", VERDICT_PASS, ward_code="WARD02"),
            _row("CS-R02", VERDICT_FAIL, ward_code="WARD02"),
        ]),
    ]
    result = compute_statistics(batches, all_clause_codes=ALL_CODES)
    assert result.comparable is True
    assert result.ranking[0].clause_code == "CS-R01"  # 2 不达标 > CS-R02 的 2 不达标？
    # CS-R01: fail=2, pass=1, decided=3, rate=1/3；CS-R02: fail=2, pass=1 → 并列 fail，
    # 再按达成率（都 1/3）→ 条款码升序 CS-R01 在前。
    by_code = {r.clause_code: r for r in result.ranking}
    assert by_code["CS-R01"].fail_count == 2
    assert by_code["CS-R01"].decided == 3
    assert by_code["CS-R01"].rate == round(1 / 3, 4)
    assert by_code["CS-R02"].fail_count == 2
    assert result.ranking[0].clause_code <= result.ranking[1].clause_code


def test_weakest_clause_is_lowest_rate():
    batches = [
        _batch("WARD01", "2026-03", [
            _row("CS-R01", VERDICT_FAIL),
            _row("CS-R01", VERDICT_FAIL),
            _row("CS-R01", VERDICT_PASS),
            _row("CS-R02", VERDICT_PASS),
            _row("CS-R02", VERDICT_PASS),
        ]),
    ]
    result = compute_statistics(batches)
    assert result.weakest is not None
    assert result.weakest.clause_code == "CS-R01"  # rate 1/3 < 1.0
    assert result.weakest.denominator_note == DENOMINATOR_NOTE


def test_consecutive_fail_wards_default_two_periods():
    """同一 ward 同一 clause 连续 2 期不达标 → 上报；只 1 期 → 不上报。"""
    batches = [
        _batch("WARD01", "2026-03", [_row("CS-R01", VERDICT_FAIL)]),
        _batch("WARD01", "2026-04", [_row("CS-R01", VERDICT_FAIL)]),
        _batch("WARD01", "2026-05", [_row("CS-R01", VERDICT_PASS)]),  # 断链
        _batch("WARD02", "2026-03", [_row("CS-R02", VERDICT_FAIL, ward_code="WARD02")]),
        _batch("WARD02", "2026-04", [_row("CS-R02", VERDICT_FAIL, ward_code="WARD02")]),
    ]
    result = compute_statistics(batches)
    pairs = {(r.ward_code, r.clause_code) for r in result.consecutive_fails}
    assert ("WARD01", "CS-R01") in pairs
    assert ("WARD02", "CS-R02") in pairs
    for row in result.consecutive_fails:
        assert row.streak >= DEFAULT_CONSECUTIVE_PERIODS == 2


def test_consecutive_fail_periods_configurable():
    batches = [
        _batch("WARD01", "2026-03", [_row("CS-R01", VERDICT_FAIL)]),
        _batch("WARD01", "2026-04", [_row("CS-R01", VERDICT_FAIL)]),
    ]
    assert len(consecutive_fail_wards(batches, min_periods=2)) == 1
    assert len(consecutive_fail_wards(batches, min_periods=3)) == 0
    with pytest.raises(ValueError):
        consecutive_fail_wards(batches, min_periods=0)


def test_consecutive_fail_cross_year():
    """跨年：2025-12 → 2026-01 是相邻期（字典序 = 时间序）。"""
    batches = [
        _batch("WARD01", "2025-12", [_row("CS-R01", VERDICT_FAIL)]),
        _batch("WARD01", "2026-01", [_row("CS-R01", VERDICT_FAIL)]),
    ]
    rows = consecutive_fail_wards(batches, min_periods=2)
    assert len(rows) == 1
    assert rows[0].periods == ("2025-12", "2026-01")


def test_blank_clauses_finds_zero_coverage():
    """只判了 R01/R02 的批次 → 空白清单含其余 12 条。"""
    batches = [
        _batch("WARD01", "2026-03", [
            _row("CS-R01", VERDICT_PASS),
            _row("CS-R02", VERDICT_FAIL),
        ]),
    ]
    result = compute_statistics(batches, all_clause_codes=ALL_CODES)
    assert set(result.blank_clauses) == set(ALL_CODES) - {"CS-R01", "CS-R02"}
    assert len(result.blank_clauses) == 12


# ---------------------------------------------------------------------------
# 异常输入：空集 / 单批次
# ---------------------------------------------------------------------------


def test_empty_input():
    result = compute_statistics([], all_clause_codes=ALL_CODES)
    assert result.comparable is True
    assert result.ranking == ()
    assert result.weakest is None
    assert result.consecutive_fails == ()
    assert result.total_rows == 0
    # 空集 → 目录条款全部空白
    assert set(result.blank_clauses) == set(ALL_CODES)


def test_single_batch_no_consecutive():
    """单批次：连续不达标必为空（期数不足 2）。"""
    batches = [_batch("WARD01", "2026-03", [_row("CS-R01", VERDICT_FAIL)])]
    result = compute_statistics(batches)
    assert result.consecutive_fails == ()
    assert result.weakest.clause_code == "CS-R01"


def test_pending_and_exempt_not_in_denominator():
    """待人工与豁免单列：不进分母，豁免不计分子。"""
    batches = [
        _batch("WARD01", "2026-03", [
            _row("CS-R01", VERDICT_PASS),
            _row("CS-R01", VERDICT_FAIL),
            _row("CS-R01", VERDICT_PENDING, staff_id="10024"),
            _row("CS-R01", VERDICT_EXEMPT, staff_id="10025",
                 operator_params={"豁免依据": "批次豁免：急诊手术豁免"}),
        ]),
    ]
    result = compute_statistics(batches)
    row = result.ranking[0]
    assert row.pass_count == 1
    assert row.fail_count == 1
    assert row.pending_count == 1
    assert row.exempt_count == 1
    assert row.decided == 2  # 分母只计已判定
    assert row.rate == 0.5  # 豁免不计分子


def test_exempt_only_clause_rate_zero_but_listed():
    """只有豁免行的条款：decided=0，rate=0，仍在排行里单列豁免计数。"""
    batches = [
        _batch("WARD01", "2026-03", [
            _row("CS-R10", VERDICT_EXEMPT, operator_params={"豁免依据": "批次豁免：急诊手术"}),
        ]),
    ]
    result = compute_statistics(batches)
    row = next(r for r in result.ranking if r.clause_code == "CS-R10")
    assert row.decided == 0
    assert row.rate == 0.0
    assert row.exempt_count == 1
    assert result.weakest is None  # 无已判定条款 → 无最薄弱


# ---------------------------------------------------------------------------
# 可比性检查：版本不一致
# ---------------------------------------------------------------------------


def test_version_mismatch_refuses_comparison():
    """批次规则集版本不一致 → comparable=False，排行 / 最薄弱 / 连续不达标为空。"""
    batches = [
        _batch("WARD01", "2026-03", [_row("CS-R01", VERDICT_FAIL)], rule_set="v1"),
        _batch("WARD01", "2026-04", [_row("CS-R01", VERDICT_FAIL)], rule_set="v2"),
    ]
    result = compute_statistics(batches, all_clause_codes=ALL_CODES)
    assert result.comparable is False
    assert result.reason
    assert "口径不可比" in result.reason
    assert result.ranking == ()
    assert result.weakest is None
    assert result.consecutive_fails == ()
    # 空白清单不依赖版本可比，仍产出
    assert set(result.blank_clauses) == set(ALL_CODES) - {"CS-R01"}


def test_same_version_comparable():
    batches = [
        _batch("WARD01", "2026-03", [_row("CS-R01", VERDICT_FAIL)], rule_set="v1"),
        _batch("WARD02", "2026-03", [_row("CS-R01", VERDICT_PASS, ward_code="WARD02")], rule_set="v1"),
    ]
    result = compute_statistics(batches)
    assert result.comparable is True
    assert result.reason == ""


# ---------------------------------------------------------------------------
# 从仓储读批次切片
# ---------------------------------------------------------------------------


def test_load_batches_from_repo():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    batch_repo = BatchRepository(conn)
    verdict_repo = VerdictRepository(conn)
    record = batch_repo.get_or_create("WARD01", "2026-03", "v1")
    verdict_repo.replace_for_batch(record.batch_ref, [
        _row("CS-R01", VERDICT_FAIL),
        _row("CS-R02", VERDICT_PASS),
    ])
    record2 = batch_repo.get_or_create("WARD01", "2026-04", "v1")
    verdict_repo.replace_for_batch(record2.batch_ref, [_row("CS-R01", VERDICT_FAIL)])
    conn.commit()

    slices = load_batches_from_repo(conn)
    assert len(slices) == 2
    result = compute_statistics(slices, all_clause_codes=ALL_CODES)
    assert result.comparable is True
    assert result.total_rows == 3
    pairs = {(r.ward_code, r.clause_code) for r in result.consecutive_fails}
    assert ("WARD01", "CS-R01") in pairs

    # 过滤：rule_set / period
    assert len(load_batches_from_repo(conn, period="2026-03")) == 1
    assert len(load_batches_from_repo(conn, rule_set="v9")) == 0
    # 空库不报错
    empty_conn = sqlite3.connect(":memory:")
    empty_conn.row_factory = sqlite3.Row
    init_db(empty_conn)
    assert load_batches_from_repo(empty_conn) == []