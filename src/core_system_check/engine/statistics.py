"""条款级统计（任务 42 · M-F 证据与产出）。

质控科看的是季度汇总，不是单批次明细。本模块回答四个真问题：

1. **条款级达成率排行** —— 哪条制度最常被违反（不达标计数 + 达成率排序）；
2. **最薄弱条款** —— 整体达成率最低的那一条；
3. **连续不达标科室** —— 同一 ward 同一 clause 在**连续期数**批次里不达标
   （期数可配，默认连续 2 期）；
4. **条款空白清单** —— 目录里从来没有被任何检查项覆盖 / 引用的条款
   （制度写在纸上却没人查）。

输入是**按批次切片的判定行**（:class:`BatchSlice` 列表，或从
:class:`~core_system_check.store.repo.VerdictRepository` 读），输出结构
:data:`StatisticsResult` **每条统计都带分母口径说明**（复用
:data:`~core_system_check.engine.verdicts.DENOMINATOR_NOTE`），便于事后解释。

口径纪律（与 :func:`~core_system_check.engine.verdicts.compliance_by_clause` 一致）：

* 达成率分母**只计已判定**（达标 ＋ 不达标）；
* 待人工单列，不进分母；
* **豁免条目不计入分子也不进分母**（单列「本期豁免」计数）。

**跨科室可比性检查**：参与比较的批次必须同 ``rule_set_version``；否则整批标
「口径不可比」——:attr:`StatisticsResult.comparable` 置 ``False`` 并给 ``reason``，
**拒绝产出比较类结果**（排行 / 最薄弱 / 连续不达标均为空）。条款空白清单是覆盖
审计、不依赖版本可比，仍照常产出。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

from core_system_check.engine.verdicts import (
    DENOMINATOR_NOTE,
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    VerdictRow,
)

#: 连续不达标科室的默认连续期数（同一 ward 同一 clause 连续几期不达标才上报）。
DEFAULT_CONSECUTIVE_PERIODS = 2


# ---------------------------------------------------------------------------
# 输入：按批次切片的判定行
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BatchSlice:
    """一个批次（病区 × 期间 × 规则集版本）的判定行切片。

    统计的可比性、连续期数、条款覆盖都按批次切片组织：``period`` 用 ``YYYY-MM``
    形态（字典序即时间序，跨年也对），``rule_set_version`` 用于跨科室可比性检查。
    """

    ward_code: str
    period: str
    rule_set_version: str
    rows: tuple[VerdictRow, ...] = ()


# ---------------------------------------------------------------------------
# 输出结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClauseRankRow:
    """排行 / 最薄弱里的一条条款统计（带分母口径说明）。"""

    clause_code: str
    pass_count: int
    fail_count: int
    pending_count: int
    exempt_count: int
    decided: int
    rate: float
    denominator_note: str = DENOMINATOR_NOTE


@dataclass(frozen=True)
class ConsecutiveFailRow:
    """一条「连续不达标科室」记录：某 ward 某 clause 连续若干期不达标。"""

    ward_code: str
    clause_code: str
    periods: tuple[str, ...]
    streak: int
    denominator_note: str = DENOMINATOR_NOTE


@dataclass(frozen=True)
class StatisticsResult:
    """四类统计的汇总结果（可比性不通过时比较类字段为空）。"""

    comparable: bool
    reason: str = ""
    denominator_note: str = DENOMINATOR_NOTE
    #: 批次切片概览（病区 / 期间 / 规则集版本），便于解释统计范围。
    batches: tuple[tuple[str, str, str], ...] = ()
    ranking: tuple[ClauseRankRow, ...] = ()
    weakest: Optional[ClauseRankRow] = None
    consecutive_fails: tuple[ConsecutiveFailRow, ...] = ()
    blank_clauses: tuple[str, ...] = ()
    #: 参与统计的判定行总数（含豁免 / 待人工，供核对）。
    total_rows: int = 0


# ---------------------------------------------------------------------------
# 内部聚合
# ---------------------------------------------------------------------------


def _is_comparable(batches: Sequence[BatchSlice]) -> tuple[bool, str]:
    """跨批次可比性：所有批次的 rule_set_version 必须一致。"""
    versions = {b.rule_set_version for b in batches}
    if len(versions) <= 1:
        return True, ""
    detail = "、".join(sorted(v for v in versions if v))
    return False, (
        f"口径不可比：参与比较的批次规则集版本不一致（{detail}），"
        "跨版本达成率无可比性，拒绝产出比较结果"
    )


def _aggregate_clause(rows: Iterable[VerdictRow]) -> dict[str, ClauseRankRow]:
    """按条款聚合判定行（分母只计已判定；豁免 / 待人工单列，不计分子分母）。"""
    buckets: dict[str, dict[str, int]] = {}
    for row in rows:
        code = row.clause_code
        if not code:
            continue  # 拒判行（无条款码）不进条款统计
        bucket = buckets.setdefault(
            code,
            {VERDICT_PASS: 0, VERDICT_FAIL: 0, VERDICT_PENDING: 0, VERDICT_EXEMPT: 0, "decided": 0},
        )
        if row.verdict in (VERDICT_PASS, VERDICT_FAIL):
            bucket[row.verdict] += 1
            bucket["decided"] += 1
        elif row.verdict == VERDICT_PENDING:
            bucket[VERDICT_PENDING] += 1
        elif row.verdict == VERDICT_EXEMPT:
            bucket[VERDICT_EXEMPT] += 1
    result: dict[str, ClauseRankRow] = {}
    for code, bucket in buckets.items():
        decided = bucket["decided"]
        rate = (bucket[VERDICT_PASS] / decided) if decided else 0.0
        result[code] = ClauseRankRow(
            clause_code=code,
            pass_count=bucket[VERDICT_PASS],
            fail_count=bucket[VERDICT_FAIL],
            pending_count=bucket[VERDICT_PENDING],
            exempt_count=bucket[VERDICT_EXEMPT],
            decided=decided,
            rate=round(rate, 4),
        )
    return result


def _clause_ranking(rows: Iterable[VerdictRow]) -> tuple[ClauseRankRow, ...]:
    """达成率排行：最常被违反的在前（不达标计数降序 → 达成率升序 → 条款码）。"""
    ranked = list(_aggregate_clause(rows).values())
    ranked.sort(key=lambda r: (-r.fail_count, r.rate, r.clause_code))
    return tuple(ranked)


def _weakest_clause(rows: Iterable[VerdictRow]) -> Optional[ClauseRankRow]:
    """最薄弱条款：已判定条款里达成率最低者（并列取不达标多者）。"""
    decided = [r for r in _aggregate_clause(rows).values() if r.decided > 0]
    if not decided:
        return None
    decided.sort(key=lambda r: (r.rate, -r.fail_count, r.clause_code))
    return decided[0]


def consecutive_fail_wards(
    batches: Sequence[BatchSlice],
    min_periods: int = DEFAULT_CONSECUTIVE_PERIODS,
) -> tuple[ConsecutiveFailRow, ...]:
    """连续不达标科室：同一 ward 同一 clause 在连续期数批次里不达标。

    「不达标」= 该 ward 该 clause 在该期**至少 1 条不达标判定**（fail_count ≥ 1）。
    「连续」= 在该 ward 有批次的期间序列里相邻（期间按 ``YYYY-MM`` 字典序 = 时间序，
    跨年也对）。返回按 (ward, clause, streak 降序) 排列的记录。
    """
    if min_periods < 1:
        raise ValueError(f"min_periods 须 ≥ 1（实际 {min_periods}）")
    # 每个 ward 的期间序列（该 ward 有批次的期间，去重 + 时间序）
    ward_periods: dict[str, list[str]] = {}
    # (ward, clause) -> {period: fail_count}
    fail_flag: dict[tuple[str, str], dict[str, int]] = {}
    for batch in batches:
        ward = batch.ward_code
        period = batch.period
        periods = ward_periods.setdefault(ward, [])
        if period not in periods:
            periods.append(period)
        for row in batch.rows:
            if not row.clause_code or row.verdict != VERDICT_FAIL:
                continue
            counter = fail_flag.setdefault((ward, row.clause_code), {})
            counter[period] = counter.get(period, 0) + 1

    result: list[ConsecutiveFailRow] = []
    for (ward, clause), counter in fail_flag.items():
        periods_sorted = sorted(ward_periods[ward])
        best_streak = 0
        best_run: list[str] = []
        current_streak = 0
        current_run: list[str] = []
        for period in periods_sorted:
            if counter.get(period, 0) >= 1:
                current_streak += 1
                current_run.append(period)
                if current_streak > best_streak:
                    best_streak = current_streak
                    best_run = list(current_run)
            else:
                current_streak = 0
                current_run = []
        if best_streak >= min_periods:
            result.append(
                ConsecutiveFailRow(
                    ward_code=ward,
                    clause_code=clause,
                    periods=tuple(best_run),
                    streak=best_streak,
                )
            )
    result.sort(key=lambda r: (-r.streak, r.ward_code, r.clause_code))
    return tuple(result)


def _blank_clauses(
    batches: Sequence[BatchSlice],
    all_clause_codes: Sequence[str],
) -> tuple[str, ...]:
    """条款空白清单：目录条款里从未被任何判定行覆盖 / 引用的条款。"""
    covered = {row.clause_code for b in batches for row in b.rows if row.clause_code}
    return tuple(code for code in all_clause_codes if code not in covered)


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def compute_statistics(
    batches: Sequence[BatchSlice],
    *,
    all_clause_codes: Sequence[str] = (),
    min_periods: int = DEFAULT_CONSECUTIVE_PERIODS,
) -> StatisticsResult:
    """对一批批次切片跑四类统计，返回带分母口径说明的结果。

    * ``all_clause_codes``：条款目录的全部条款码（缺省空 → 空白清单为空）；
    * ``min_periods``：连续不达标科室的连续期数（默认 2）；
    * 版本不一致 → :attr:`StatisticsResult.comparable` 置 ``False``，比较类
      字段（排行 / 最薄弱 / 连续不达标）为空，仅条款空白清单照常产出。
    """
    batches = list(batches)
    comparable, reason = _is_comparable(batches)
    all_rows = [row for b in batches for row in b.rows]
    batch_overview = tuple((b.ward_code, b.period, b.rule_set_version) for b in batches)

    blank = _blank_clauses(batches, all_clause_codes)

    if not comparable:
        return StatisticsResult(
            comparable=False,
            reason=reason,
            denominator_note=DENOMINATOR_NOTE,
            batches=batch_overview,
            ranking=(),
            weakest=None,
            consecutive_fails=(),
            blank_clauses=blank,
            total_rows=len(all_rows),
        )

    ranking = _clause_ranking(all_rows)
    weakest = _weakest_clause(all_rows)
    consecutive = consecutive_fail_wards(batches, min_periods)
    return StatisticsResult(
        comparable=True,
        reason="",
        denominator_note=DENOMINATOR_NOTE,
        batches=batch_overview,
        ranking=ranking,
        weakest=weakest,
        consecutive_fails=consecutive,
        blank_clauses=blank,
        total_rows=len(all_rows),
    )


# ---------------------------------------------------------------------------
# 从仓储读批次切片（CLI stats 子命令用；惰性 import 避免 engine→store 硬依赖）
# ---------------------------------------------------------------------------


def load_batches_from_repo(
    conn,
    *,
    rule_set: Optional[str] = None,
    period: Optional[str] = None,
) -> list[BatchSlice]:
    """从 :class:`~core_system_check.store.repo` 读判定行，组装批次切片。

    * ``rule_set`` / ``period`` 过滤批次（None = 不过滤）；
    * 只取库里已落库的批次；空库返回空列表（统计自然为空，不报错）。
    """
    from core_system_check.store.repo import BatchRepository, VerdictRepository

    batch_repo = BatchRepository(conn)
    verdict_repo = VerdictRepository(conn)
    slices: list[BatchSlice] = []
    for record in batch_repo.list_all():
        if rule_set is not None and record.rule_set_version != rule_set:
            continue
        if period is not None and record.period != period:
            continue
        rows = tuple(verdict_repo.list_for_batch(record.batch_ref))
        slices.append(
            BatchSlice(
                ward_code=record.ward_code,
                period=record.period,
                rule_set_version=record.rule_set_version,
                rows=rows,
            )
        )
    return slices


__all__ = [
    "DEFAULT_CONSECUTIVE_PERIODS",
    "BatchSlice",
    "ClauseRankRow",
    "ConsecutiveFailRow",
    "StatisticsResult",
    "compute_statistics",
    "consecutive_fail_wards",
    "load_batches_from_repo",
]