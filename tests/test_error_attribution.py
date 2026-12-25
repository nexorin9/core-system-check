"""误判归因与修订闭环的测试（任务 33 · M-D）。

覆盖：

1. **四种归因分类各能命中**（构造用例，不依赖真误判存在）：算子边界 / 口径缺失 /
   条款理解 / 标注存疑；
2. **修订闭环**：可回滚口径参数覆盖层 → ``rule_set_version`` 自动抬升 →
   VersionRegistry 留痕 → 重跑对拍结果可复现；
3. **跨版本对比**：构造变差场景的夹具数据，对比报告能**显式标出**变差条款。
"""

from __future__ import annotations

import json
import pathlib

import pytest

from core_system_check.clauses.catalog import load_catalog
from core_system_check.clauses.version import VersionRegistry
from core_system_check.gold.attribution import (
    ATTR_ANNOTATION_DOUBT,
    ATTR_CALIBER_MISSING,
    ATTR_CLAUSE_INTERPRETATION,
    ATTR_OPERATOR_BOUNDARY,
    attribute_all,
    attribution_distribution,
    attribute_mismatch,
)
from core_system_check.gold.matrix import (
    CaseMatch,
    run_matrix,
)
from core_system_check.gold.revision import (
    ClauseOverride,
    VersionSnapshot,
    apply_overrides,
    compare_snapshots,
    overridden_rule_set_version,
    record_revision,
    render_comparison_markdown,
    suggest_override_for,
)


def _match(case_id: str, expected: str, actual, *, clause: str = "CS-R01", reason_code: str = "",
           decision_path: tuple = ("解析", "实体绑定", "规则"), observed_count=None, threshold=None,
           operator_params=None, is_negative: bool = False, negative_kind: str = "") -> CaseMatch:
    return CaseMatch(
        case_id=case_id,
        clause_code=clause,
        session_id="T",
        is_negative=is_negative,
        negative_kind=negative_kind,
        expected_verdict=expected,
        actual_verdict=actual,
        matched=expected == actual,
        match_tier="clause" if actual is not None else "none",
        reason_code=reason_code,
        decision_path=decision_path,
        observed_count=observed_count,
        threshold=threshold,
        operator_params=operator_params or {},
    )


# ---------------------------------------------------------------------------
# 1. 四种归因分类各能命中（构造用例）
# ---------------------------------------------------------------------------


def test_attribution_operator_boundary_by_threshold_delta():
    """算子边界：方向性误判且观察值与阈值恰差 1。"""
    match = _match("GOLD-T-AT-001", "达标", "不达标", observed_count=1, threshold=2)
    attribution = attribute_mismatch(match)
    assert attribution is not None
    assert attribution.category == ATTR_OPERATOR_BOUNDARY
    assert "阈值边界" in attribution.rationale
    # 定位信息：case_id + 条款 + 算子参数 + decision_path
    assert attribution.case_id == "GOLD-T-AT-001"
    assert attribution.clause_code == "CS-R01"
    assert attribution.locator["observed_count"] == 1
    assert attribution.locator["decision_path"] == ["解析", "实体绑定", "规则"]


def test_attribution_operator_boundary_deadline():
    """算子边界（时限口径）：实际用时 11 分钟 vs 阈值 10 分钟，差 ≤1 单位。"""
    match = _match(
        "GOLD-T-AT-002", "达标", "不达标", clause="CS-R06",
        threshold={"amount": 10, "unit": "minute"},
        operator_params={"实际用时": "11分钟", "阈值": "10 minute"},
    )
    attribution = attribute_mismatch(match)
    assert attribution is not None
    assert attribution.category == ATTR_OPERATOR_BOUNDARY


def test_attribution_caliber_missing():
    """口径缺失：实际=待人工 且 reason_code 属口径/数据未登记族。"""
    for reason in ("E_CALENDAR_UNREGISTERED", "E_LEVEL_UNREGISTERED", "E_THRESHOLD_UNRESOLVED",
                   "E_ROSTER_MISSING", "E_SEMANTIC_UNAVAILABLE"):
        match = _match(f"GOLD-T-AT-{reason}", "不达标", "待人工", reason_code=reason,
                       decision_path=("解析", "实体绑定", "规则"))
        attribution = attribute_mismatch(match)
        assert attribution is not None, reason
        assert attribution.category == ATTR_CALIBER_MISSING, reason
        assert reason in attribution.rationale


def test_attribution_clause_interpretation_reject_scope():
    """条款理解：实际=待人工（记录范围拒判族）但期望为确定结论。"""
    match = _match(
        "GOLD-T-AT-003", "达标", "待人工", reason_code="E_RECORD_UNATTRIBUTABLE",
        decision_path=("解析",), is_negative=False,
    )
    attribution = attribute_mismatch(match)
    assert attribution is not None
    assert attribution.category == ATTR_CLAUSE_INTERPRETATION
    assert "拒判范围" in attribution.rationale
    assert attribution.locator["reject_node"] == "解析"  # 拒判位置可核对


def test_attribution_clause_interpretation_direction():
    """条款理解：方向性误判但非阈值边界（观察值差 >1）。"""
    match = _match("GOLD-T-AT-004", "达标", "不达标", observed_count=5, threshold=2)
    attribution = attribute_mismatch(match)
    assert attribution is not None
    assert attribution.category == ATTR_CLAUSE_INTERPRETATION


def test_attribution_clause_interpretation_exemption():
    """条款理解：期望本期豁免但实际未豁免（reason_code 不在口径/拒判族 → 豁免规则命中）。"""
    match = _match("GOLD-T-AT-005", "本期豁免", "待人工", reason_code="E_PREOP_DISCUSSION_MISSING")
    attribution = attribute_mismatch(match)
    assert attribution is not None
    assert attribution.category == ATTR_CLAUSE_INTERPRETATION
    assert "豁免" in attribution.rationale

    # 规则次序说明：实际=待人工 且 reason 属口径族时，口径缺失优先于豁免范围
    # （按 reason_code 可判定化归因，判据写死在 attribution.py docstring）。
    caliber_first = _match("GOLD-T-AT-005B", "本期豁免", "待人工", reason_code="E_ROSTER_MISSING")
    assert attribute_mismatch(caliber_first).category == ATTR_CALIBER_MISSING


def test_attribution_annotation_doubt_decided_when_expected_pending():
    """标注存疑：期望待人工但系统给出确定结论 → 复核标注，不自动修订。"""
    match = _match("GOLD-T-AT-006", "待人工", "达标", is_negative=True, negative_kind="应判不出")
    attribution = attribute_mismatch(match)
    assert attribution is not None
    assert attribution.category == ATTR_ANNOTATION_DOUBT
    assert "复核" in attribution.rationale


def test_attribution_annotation_doubt_fallback():
    """标注存疑（兜底）：无覆盖行 / reason_code 不在已登记族。"""
    match = _match("GOLD-T-AT-007", "达标", None, reason_code="")
    attribution = attribute_mismatch(match)
    assert attribution is not None
    assert attribution.category == ATTR_ANNOTATION_DOUBT

    match_unknown = _match("GOLD-T-AT-008", "待人工", "不达标", reason_code="E_SOMETHING_NEW")
    attribution_unknown = attribute_mismatch(match_unknown)
    assert attribution_unknown is not None
    assert attribution_unknown.category == ATTR_ANNOTATION_DOUBT


def test_attribution_none_for_correct_cases():
    """非误判不归因（attribute_mismatch 返回 None）。"""
    assert attribute_mismatch(_match("GOLD-T-AT-009", "达标", "达标")) is None
    # 正确拒判（应判不出 → 待人工）不是误判
    assert attribute_mismatch(
        _match("GOLD-T-AT-010", "待人工", "待人工", is_negative=True, negative_kind="应判不出")
    ) is None


def test_attribution_distribution_counts():
    """归因分布：四类恒在（零条计 0），构造混合误判可统计。"""
    matches = [
        _match("C-1", "达标", "不达标", observed_count=1, threshold=2),          # 算子边界
        _match("C-2", "不达标", "待人工", reason_code="E_LEVEL_UNREGISTERED"),   # 口径缺失
        _match("C-3", "达标", "待人工", reason_code="E_RECORD_TYPE_REJECTED"),   # 条款理解
        _match("C-4", "待人工", "达标", is_negative=True, negative_kind="应拒绝"),  # 标注存疑
        _match("C-5", "达标", "达标"),                                            # 非误判
    ]
    dist = attribution_distribution(matches)
    assert dist == {
        ATTR_OPERATOR_BOUNDARY: 1,
        ATTR_CALIBER_MISSING: 1,
        ATTR_CLAUSE_INTERPRETATION: 1,
        ATTR_ANNOTATION_DOUBT: 1,
    }
    attributed = attribute_all(matches)
    assert len(attributed) == 4
    assert [item.case_id for item in attributed] == ["C-1", "C-2", "C-3", "C-4"]  # 按 case_id 排序


# ---------------------------------------------------------------------------
# 2. 修订闭环：版本抬升 + 留痕 + 重跑可复现
# ---------------------------------------------------------------------------


def test_override_bumps_rule_set_version():
    """可回滚口径参数覆盖 → rule_set_version 自动抬升（目录哈希变化）。"""
    catalog = load_catalog()
    base = overridden_rule_set_version(catalog, [])
    revised = overridden_rule_set_version(catalog, [ClauseOverride("CS-R01", "threshold", 3, "演示修订")])
    assert base != revised
    # 回滚 = 丢弃覆盖层：版本回到基线
    assert overridden_rule_set_version(catalog, []) == base


def test_apply_overrides_is_pure_and_rollbackable():
    """覆盖层作用于目录是纯函数：原目录不变（回滚即还原）。"""
    catalog = load_catalog()
    original_threshold = catalog.get("CS-R01").threshold
    revised = apply_overrides(catalog, [ClauseOverride("CS-R01", "threshold", 3)])
    assert catalog.get("CS-R01").threshold == original_threshold == 2
    assert revised.get("CS-R01").threshold == 3
    # 错配显式报错
    with pytest.raises(ValueError):
        apply_overrides(catalog, [ClauseOverride("CS-R99", "threshold", 3)])
    with pytest.raises(ValueError):
        apply_overrides(catalog, [ClauseOverride("CS-R01", "不存在的字段", 3)])


def test_revision_registry_trace(tmp_path):
    """修订经 VersionRegistry 留痕（只增不改），变更记录可核对。"""
    catalog = load_catalog()
    registry = VersionRegistry(tmp_path / "versions.json")
    first = record_revision(registry, catalog, [], recorded_at="2026-12-22T00:00:00+08:00")
    assert first.changed_items == ("initial",)
    second = record_revision(
        registry, catalog, [ClauseOverride("CS-R01", "threshold", 3, "边界修订")],
        recorded_at="2026-12-22T01:00:00+08:00",
    )
    assert "catalog" in second.changed_items
    assert second.previous_version == first.rule_set_version
    assert second.rule_set_version != first.rule_set_version
    history = registry.history()
    assert len(history) == 2  # 只增不改
    payload = json.loads((tmp_path / "versions.json").read_text(encoding="utf-8"))
    assert payload[1]["rule_set_version"] == second.rule_set_version


def test_suggest_override_only_for_operator_boundary():
    """自动修订建议只对算子边界给出；其余分类交人工（标注存疑永不自动改）。"""
    catalog = load_catalog()
    boundary = attribute_mismatch(_match("S-1", "达标", "不达标", observed_count=1, threshold=2))
    suggestion = suggest_override_for(boundary, catalog)
    assert suggestion is not None
    assert suggestion.clause_code == "CS-R01" and suggestion.field == "threshold" and suggestion.value == 1

    caliber = attribute_mismatch(_match("S-2", "不达标", "待人工", reason_code="E_LEVEL_UNREGISTERED"))
    assert suggest_override_for(caliber, catalog) is None

    doubt = attribute_mismatch(_match("S-3", "待人工", "达标", is_negative=True, negative_kind="应拒绝"))
    assert suggest_override_for(doubt, catalog) is None


def test_revision_rerun_is_reproducible():
    """修订后重跑对拍：同覆盖层两次重跑结论逐例一致（可复现）。"""
    catalog = load_catalog()
    overrides = [ClauseOverride("CS-R01", "threshold", 3, "构造变差场景")]
    revised = apply_overrides(catalog, overrides)
    report_a = run_matrix(catalog=revised)
    report_b = run_matrix(catalog=revised)
    rows_a = [(m.case_id, m.actual_verdict) for m in report_a.deterministic]
    rows_b = [(m.case_id, m.actual_verdict) for m in report_b.deterministic]
    assert rows_a == rows_b
    # 覆盖层确实改变了判定（阈值 2→3 使部分原达标用例变不达标）→ 版本抬升留痕于报告
    base_report = run_matrix()
    assert report_a.rule_set_version != base_report.rule_set_version
    assert report_a.det_metrics.misjudges > 0  # 构造的变差场景确实产生误判


# ---------------------------------------------------------------------------
# 3. 跨版本对比：变差显式标出（构造夹具数据，不依赖真误判存在）
# ---------------------------------------------------------------------------


def _snapshot(label: str, version: str, clause_stats: dict) -> VersionSnapshot:
    from core_system_check.gold.matrix import SubsetMetrics

    per_clause = {}
    for code, (tp, fp, fn, misjudges) in clause_stats.items():
        precision = tp / (tp + fp) if (tp + fp) else None
        recall = tp / (tp + fn) if (tp + fn) else None
        per_clause[code] = SubsetMetrics(
            scope=code, case_count=tp + fp + fn, confusion={}, tp=tp, fp=fp, fn=fn,
            precision=precision, recall=recall, reject_rate=0.0, pending_rate_raw=0.0,
            correct_refusals=0, misjudges=misjudges,
        )
    total_tp = sum(s[0] for s in clause_stats.values())
    total_fp = sum(s[1] for s in clause_stats.values())
    total_fn = sum(s[2] for s in clause_stats.values())
    overall = SubsetMetrics(
        scope="整体", case_count=total_tp + total_fp + total_fn, confusion={},
        tp=total_tp, fp=total_fp, fn=total_fn,
        precision=total_tp / (total_tp + total_fp) if (total_tp + total_fp) else None,
        recall=total_tp / (total_tp + total_fn) if (total_tp + total_fn) else None,
        reject_rate=0.0, pending_rate_raw=0.0, correct_refusals=0,
        misjudges=sum(s[3] for s in clause_stats.values()),
    )
    return VersionSnapshot(version_label=label, rule_set_version=version, overall=overall, per_clause=per_clause)


def test_compare_snapshots_flags_worsened_clause():
    """跨版本对比：CS-R01 变差被显式标出（构造夹具数据）。"""
    previous = _snapshot("v1", "v1-aaaa", {"CS-R01": (10, 0, 0, 0), "CS-R02": (5, 0, 0, 0)})
    current = _snapshot("v2", "v1-bbbb", {"CS-R01": (6, 4, 4, 8), "CS-R02": (5, 0, 0, 0)})
    comparison = compare_snapshots(previous, current)
    assert comparison["worsened"] is True
    assert "CS-R01" in comparison["degraded_scopes"]
    assert "CS-R02" not in comparison["degraded_scopes"]
    assert "整体" in comparison["degraded_scopes"]
    md = render_comparison_markdown(comparison)
    assert "变差" in md
    assert "CS-R01" in md
    assert "precision 下降" in md


def test_compare_snapshots_no_regression_when_improved():
    """指标变好时不标变差（对比函数双向可用）。"""
    previous = _snapshot("v1", "v1-aaaa", {"CS-R01": (6, 4, 4, 8)})
    current = _snapshot("v2", "v1-bbbb", {"CS-R01": (10, 0, 0, 0)})
    comparison = compare_snapshots(previous, current)
    assert comparison["worsened"] is False
    assert comparison["degraded_scopes"] == []


def test_revision_cycle_end_to_end_on_real_engine():
    """修订闭环端到端（真跑引擎）：基线全对 → 阈值覆盖抬版本 → 重跑变差 → 对比标出条款。"""
    catalog = load_catalog()
    base_report = run_matrix()
    assert base_report.check.passed is True  # 基线（真实金标准）达标
    base_snapshot = VersionSnapshot.from_report(base_report, "v1-baseline")

    overrides = [ClauseOverride("CS-R01", "threshold", 3, "构造变差：工作日阈值 2→3")]
    revised_catalog = apply_overrides(catalog, overrides)
    revised_report = run_matrix(catalog=revised_catalog)
    assert revised_report.rule_set_version != base_report.rule_set_version
    revised_snapshot = VersionSnapshot.from_report(revised_report, "v2-threshold3", overrides=overrides)

    comparison = compare_snapshots(base_snapshot, revised_snapshot)
    assert comparison["worsened"] is True
    assert "CS-R01" in comparison["degraded_scopes"]
    md = render_comparison_markdown(comparison)
    assert "CS-R01" in md and "变差" in md