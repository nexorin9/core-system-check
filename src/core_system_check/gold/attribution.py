"""误判归因与修订闭环（任务 33 · M-D）。

每条误判给出**归因分类**（四类，判据可判定化、按序首中即停）：

====================  ==========================================================
归因分类              判据（基于判定行 reason_code / decision_path / 阈值与观察值）
====================  ==========================================================
口径缺失              实际=待人工 且 reason_code 属「口径/数据未登记」族
                      （E_CALENDAR_UNREGISTERED / E_LEVEL_UNREGISTERED /
                      E_THRESHOLD_UNRESOLVED / E_ROSTER_MISSING / E_VALUE_MISSING /
                      E_TIME_FIELD_MISSING / E_MINUTE_PRECISION_MISSING /
                      E_ENTITY_UNBOUND / E_CAPABILITY_MISSING / E_PARTICIPANTS_MISSING /
                      E_SIGNATURE_MISSING / E_NEGATIVE_TIME_DELTA / E_FIELD_MISSING /
                      E_SEMANTIC_UNAVAILABLE / E_SEMANTIC_PENDING /
                      E_SEMANTIC_INVALID_OUTPUT）—— 系统诚实停在口径缺口，
                      修订方向 = 补登记口径 / 参数 / 数据，不改判定逻辑。
条款理解              ① 实际=待人工 且 reason_code 属「记录范围拒判」族
                      （E_RECORD_UNATTRIBUTABLE / E_SOURCE_CONFLICT /
                      E_ENTITY_CONFLICT / E_CROSS_WARD_PROXY / E_RECORD_TYPE_REJECTED /
                      E_EXEMPT_NO_REASON / E_EXEMPT_MALFORMED / E_PARSE_BAD_BOOL /
                      E_PARSE_EMPTY_FIELD / E_DUPLICATE_RECORD_ID）且期望为确定结论
                      —— 拒判范围与标注理解不一致；
                      ② 期望=本期豁免 且 实际≠本期豁免 —— 豁免口径未达/未实现；
                      ③ 期望与实际都是确定结论但方向相反且非阈值边界 —— 算子
                      计数/比较逻辑与标注判读不一致。修订方向 = 对齐条款范围理解。
算子边界              期望与实际都是确定结论但方向相反，且差异恰在阈值/边界上
                      （观察次数与整数阈值相差 ≤1；或时限口径的实际用时与阈值
                      相差 ≤1 个单位）—— 修订方向 = 调阈值参数或边界比较口径
                      （「恰好等于阈值按制度口径判达标」这类 ≤/< 纪律）。
标注存疑              ① 期望=待人工 但实际给出确定结论 —— 标注的「不可判」判断
                      需人工复核（输入可能本就足够判定）；
                      ② 无法定位判定行 / reason_code 不在任何已登记族 —— 现有
                      decision_path 无法归因。修订方向 = 人工复核标注，不自动修订
                      （金标准夹具是只读人工标注，本模块不改 tests/gold/）。
====================  ==========================================================

任务示例口径的落位：「decision_path 止于解析节点且 reason_code=E_RECORD_TYPE_REJECTED
→ 条款理解或标注存疑」—— 本模块把 E_RECORD_TYPE_REJECTED 归入「记录范围拒判」族：
期望为确定结论时归**条款理解**（拒判范围过宽），期望为待人工却给出确定结论时归
**标注存疑**（复核标注）。

**修订闭环**（:mod:`core_system_check.gold.revision`）：修订优先写成**可回滚的
口径参数**（条款目录 threshold/参数的覆盖层，不直接改 catalog.yaml / operators.py
的判定逻辑）→ ``rule_set_version`` 经 :mod:`core_system_check.clauses.version`
的目录内容哈希**自动抬升** → 重跑对拍 → 与上一版混淆矩阵并排对比，指标变差时
报告**显式标出**变差在哪个条款上。版本变更经 VersionRegistry 留痕（只增不改）。
"""

from __future__ import annotations

import dataclasses
from typing import Optional, Sequence

from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
)
from core_system_check.gold.matrix import CaseMatch

#: 归因分类常量（四类）。
ATTR_CALIBER_MISSING = "口径缺失"
ATTR_CLAUSE_INTERPRETATION = "条款理解"
ATTR_OPERATOR_BOUNDARY = "算子边界"
ATTR_ANNOTATION_DOUBT = "标注存疑"

ATTRIBUTION_CATEGORIES: tuple[str, ...] = (
    ATTR_OPERATOR_BOUNDARY,
    ATTR_CALIBER_MISSING,
    ATTR_CLAUSE_INTERPRETATION,
    ATTR_ANNOTATION_DOUBT,
)

#: 「口径/数据未登记」族 reason_code（→ 口径缺失）。
CALIBER_MISSING_CODES: frozenset[str] = frozenset(
    {
        "E_CALENDAR_UNREGISTERED",
        "E_LEVEL_UNREGISTERED",
        "E_THRESHOLD_UNRESOLVED",
        "E_ROSTER_MISSING",
        "E_VALUE_MISSING",
        "E_TIME_FIELD_MISSING",
        "E_MINUTE_PRECISION_MISSING",
        "E_ENTITY_UNBOUND",
        "E_CAPABILITY_MISSING",
        "E_PARTICIPANTS_MISSING",
        "E_SIGNATURE_MISSING",
        "E_NEGATIVE_TIME_DELTA",
        "E_FIELD_MISSING",
        "E_SEMANTIC_UNAVAILABLE",
        "E_SEMANTIC_PENDING",
        "E_SEMANTIC_INVALID_OUTPUT",
    }
)

#: 「记录范围拒判」族 reason_code（期望确定结论时 → 条款理解）。
REJECT_SCOPE_CODES: frozenset[str] = frozenset(
    {
        "E_RECORD_UNATTRIBUTABLE",
        "E_SOURCE_CONFLICT",
        "E_ENTITY_CONFLICT",
        "E_CROSS_WARD_PROXY",
        "E_RECORD_TYPE_REJECTED",
        "E_EXEMPT_NO_REASON",
        "E_EXEMPT_MALFORMED",
        "E_PARSE_BAD_BOOL",
        "E_PARSE_EMPTY_FIELD",
        "E_DUPLICATE_RECORD_ID",
    }
)

#: 时限单位 → 秒（算子边界核对用，与 engine/operators.py 同口径）。
_UNIT_SECONDS = {"minute": 60, "hour": 3600, "day": 86400}


@dataclasses.dataclass(frozen=True)
class Attribution:
    """一条误判的归因结果：分类 + 判据 + 定位信息。"""

    case_id: str
    clause_code: str
    category: str
    rationale: str
    locator: dict  # decision_path 拒判节点 / reason_code / 算子参数摘要

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def _is_threshold_boundary(match: CaseMatch) -> bool:
    """阈值边界判据：观察次数与整数阈值相差 ≤1，或时限差 ≤1 个单位。"""
    threshold = match.threshold
    observed = match.observed_count
    if isinstance(threshold, int) and not isinstance(threshold, bool):
        if isinstance(observed, int) and not isinstance(observed, bool):
            if abs(observed - threshold) <= 1:
                return True
    if isinstance(threshold, dict):
        amount = threshold.get("amount")
        unit = threshold.get("unit")
        if isinstance(amount, int) and not isinstance(amount, bool) and unit in _UNIT_SECONDS:
            # 时限类：operator_params 带「实际用时」时核对分钟数与阈值差 ≤1 个单位。
            actual = str(match.operator_params.get("实际用时", ""))
            minutes = _parse_actual_minutes(actual)
            if minutes is not None:
                limit_minutes = amount * _UNIT_SECONDS[unit] // 60
                if abs(minutes - limit_minutes) <= _UNIT_SECONDS[unit] // 60:
                    return True
    return False


def _parse_actual_minutes(text: str) -> Optional[int]:
    """「8小时30分钟」/「25小时」/「13分钟」→ 分钟数；解析失败返回 None。"""
    import re

    text = text.strip()
    if not text:
        return None
    hours = re.search(r"(\d+)\s*小时", text)
    minutes = re.search(r"(\d+)\s*分钟", text)
    if not hours and not minutes:
        return None
    return (int(hours.group(1)) if hours else 0) * 60 + (int(minutes.group(1)) if minutes else 0)


def attribute_mismatch(match: CaseMatch) -> Optional[Attribution]:
    """对一条误判给出归因（非误判返回 None）。四类判据按序首中即停（见模块 docstring）。"""
    if not match.is_misjudge:
        return None

    expected = match.expected_verdict
    actual = match.actual_verdict
    reason = match.reason_code
    locator = {
        "decision_path": list(match.decision_path),
        "reject_node": match.decision_path[-1] if match.decision_path else "",
        "reason_code": reason,
        "operator_params": {
            key: value
            for key, value in match.operator_params.items()
            if key in ("缺项", "观察次数", "阈值", "group", "拒判原因", "拒判节点", "ISO周", "级别口径")
        },
        "observed_count": match.observed_count,
        "threshold": match.threshold,
    }

    decided = (VERDICT_PASS, VERDICT_FAIL)

    # ① 口径缺失：实际待人工 + 口径/数据未登记族 reason_code。
    if actual == VERDICT_PENDING and reason in CALIBER_MISSING_CODES:
        return Attribution(
            case_id=match.case_id,
            clause_code=match.clause_code,
            category=ATTR_CALIBER_MISSING,
            rationale=f"实际=待人工且 reason_code={reason} 属口径/数据未登记族 —— 系统诚实停在口径缺口",
            locator=locator,
        )

    # ② 条款理解（拒判范围）：实际待人工 + 记录范围拒判族 + 期望确定结论。
    if actual == VERDICT_PENDING and reason in REJECT_SCOPE_CODES and expected in decided:
        return Attribution(
            case_id=match.case_id,
            clause_code=match.clause_code,
            category=ATTR_CLAUSE_INTERPRETATION,
            rationale=(
                f"实际=待人工且 reason_code={reason} 属记录范围拒判族，但期望为确定结论 "
                f"{expected} —— 拒判范围与标注理解不一致"
            ),
            locator=locator,
        )

    # ③ 条款理解（豁免范围）：期望本期豁免但实际未豁免。
    if expected == VERDICT_EXEMPT and actual != VERDICT_EXEMPT:
        return Attribution(
            case_id=match.case_id,
            clause_code=match.clause_code,
            category=ATTR_CLAUSE_INTERPRETATION,
            rationale=f"期望=本期豁免但实际={actual or '无判定行'} —— 豁免口径未达/未实现",
            locator=locator,
        )

    # ④ 算子边界：方向性误判且差异恰在阈值/边界上。
    if expected in decided and actual in decided:
        if _is_threshold_boundary(match):
            return Attribution(
                case_id=match.case_id,
                clause_code=match.clause_code,
                category=ATTR_OPERATOR_BOUNDARY,
                rationale=(
                    f"期望={expected} 实际={actual}，观察值={match.observed_count} 阈值={match.threshold} "
                    f"—— 差异恰在阈值边界（±1）上"
                ),
                locator=locator,
            )
        # ⑤ 条款理解（结论方向）：非边界的反向结论。
        return Attribution(
            case_id=match.case_id,
            clause_code=match.clause_code,
            category=ATTR_CLAUSE_INTERPRETATION,
            rationale=f"期望={expected} 实际={actual}，非阈值边界的反向结论 —— 算子计数/比较逻辑与标注判读不一致",
            locator=locator,
        )

    # ⑥ 标注存疑：期望待人工但系统给出确定结论（复核标注的「不可判」判断）。
    if expected == VERDICT_PENDING and actual in decided:
        return Attribution(
            case_id=match.case_id,
            clause_code=match.clause_code,
            category=ATTR_ANNOTATION_DOUBT,
            rationale=(
                f"期望=待人工但实际={actual} —— 标注的「不可判」判断需人工复核"
                f"（输入可能本就足够判定）；不自动修订金标准"
            ),
            locator=locator,
        )

    # ⑦ 标注存疑（兜底）：无法定位判定行 / reason_code 不在已登记族。
    return Attribution(
        case_id=match.case_id,
        clause_code=match.clause_code,
        category=ATTR_ANNOTATION_DOUBT,
        rationale=(
            f"实际={actual or '无判定行'}、reason_code={reason or '—'} 不在任何已登记归因族 —— "
            f"现有 decision_path 无法自动归因，需人工复核"
        ),
        locator=locator,
    )


def attribute_all(matches: Sequence[CaseMatch]) -> list[Attribution]:
    """对全部误判归因（非误判跳过），按 case_id 排序。"""
    results = [attribute_mismatch(match) for match in matches]
    return sorted((item for item in results if item is not None), key=lambda item: item.case_id)


def attribution_distribution(matches: Sequence[CaseMatch]) -> dict[str, int]:
    """归因分布：{分类: 条数}（四类恒在，零条计 0）。"""
    dist = {category: 0 for category in ATTRIBUTION_CATEGORIES}
    for attribution in attribute_all(matches):
        dist[attribution.category] += 1
    return dist