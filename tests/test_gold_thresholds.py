"""门槛断言 + 跨版本趋势 + 连续不达标自动降级开关的测试（任务 34 · M-D）。

覆盖（任务 34 步骤 4）：

1. 构造不达标数据触发失败并打印最差 10 条；
2. 连续两轮不达标触发降级（语义条款整体切全待人工，状态文件落盘）；
3. 达标时降级不触发（计数器清零逻辑）；
4. 跨版本对比能标出变差条款（报告生成函数 + 断言）。

门槛口径与任务 9 同一口径函数（``matrix.check_thresholds``）—— 本文件不再
定义第二套口径，只消费它。
"""

from __future__ import annotations

import json
import pathlib

import pytest

from core_system_check.gold.attribution import (
    ATTR_ANNOTATION_DOUBT,
    ATTR_CALIBER_MISSING,
    ATTR_CLAUSE_INTERPRETATION,
    ATTR_OPERATOR_BOUNDARY,
    attribution_distribution,
)
from core_system_check.gold.matrix import (
    PRECISION_MIN,
    RECALL_MIN,
    REJECT_RATE_MAX,
    CaseMatch,
    SubsetMetrics,
    check_thresholds,
    compute_metrics,
    run_matrix,
)
from core_system_check.gold.revision import (
    SEMANTIC_MODE_ALL_MANUAL,
    SEMANTIC_MODE_NORMAL,
    DemotionSwitch,
    VersionSnapshot,
    compare_snapshots,
    render_comparison_markdown,
)


def _match(case_id: str, expected: str, actual, *, clause: str = "CS-R01", reason_code: str = "",
           observed_count=None, threshold=None) -> CaseMatch:
    return CaseMatch(
        case_id=case_id,
        clause_code=clause,
        session_id="T",
        is_negative=False,
        negative_kind="",
        expected_verdict=expected,
        actual_verdict=actual,
        matched=expected == actual,
        match_tier="clause",
        reason_code=reason_code,
        decision_path=("解析", "实体绑定", "规则"),
        observed_count=observed_count,
        threshold=threshold,
        operator_params={},
    )


# ---------------------------------------------------------------------------
# 1. 构造不达标数据触发失败并打印最差 10 条
# ---------------------------------------------------------------------------


def test_threshold_failure_prints_worst_ten():
    """构造 12 条方向性误判 + 若干正确拒判 → 门槛不达标，最差 10 条可打印。"""
    matches = [_match(f"GOLD-TF-{i:03d}", "达标", "不达标", observed_count=1, threshold=2) for i in range(12)]
    matches += [_match(f"GOLD-TF-P{i:03d}", "待人工", "待人工", clause="CS-R02") for i in range(8)]
    metrics = compute_metrics("构造不达标", matches)
    check = check_thresholds(matches, metrics)

    assert check.passed is False
    assert check.precision_ok is False  # precision = 0/12 = 0 < 0.90
    assert check.recall_ok is False     # recall = 0/12 = 0 < 0.85
    assert check.reject_rate_ok is True  # 无「该判而拒判」→ 门槛口径拒判率 0

    text = check.describe_worst(10)
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 10  # 截断到最差 10 条
    assert "GOLD-TF-" in text
    # 打印内容含 case_id / 期望 / 实际 / 条款 / decision_path 或算子参数
    first = lines[0]
    assert "期望=达标" in first and "实际=不达标" in first
    assert "CS-R01" in first


def test_threshold_failure_on_reject_rate():
    """构造「该判而拒判」超 15% → 拒判率门槛不达标（正确拒判不计入）。"""
    matches = []
    # 10 例该判而拒判（期望确定结论、实际待人工）+ 90 例全对 → 拒判率 10/100 = 10%... 
    # 调整为 16 例该判而拒判 → 16% > 15%
    for i in range(16):
        matches.append(_match(f"GOLD-TR-{i:03d}", "达标", "待人工", reason_code="E_ROSTER_MISSING"))
    for i in range(84):
        matches.append(_match(f"GOLD-TR-OK{i:03d}", "达标", "达标"))
    metrics = compute_metrics("构造拒判率超标", matches)
    check = check_thresholds(matches, metrics)
    assert metrics.reject_rate == pytest.approx(0.16)
    assert check.reject_rate_ok is False
    assert check.passed is False
    # precision 分母只含实际确定结论（84 例全对）→ precision = 1.0
    assert check.precision_ok is True


def test_threshold_pass_on_real_gold_subset():
    """真实金标准确定性子集达标（与任务 9 真跑同一口径函数）。"""
    report = run_matrix()
    assert report.check.passed is True
    assert report.det_metrics.precision >= PRECISION_MIN
    assert report.det_metrics.recall >= RECALL_MIN
    assert report.det_metrics.reject_rate <= REJECT_RATE_MAX


# ---------------------------------------------------------------------------
# 2. 连续两轮不达标触发降级
# ---------------------------------------------------------------------------


def test_demotion_triggered_after_two_consecutive_failures(tmp_path):
    """连续两轮门槛不达标 → 语义条款整体切「全待人工」（all_manual），状态落盘。"""
    switch = DemotionSwitch(tmp_path / "demotion_state.json")
    state_path = tmp_path / "demotion_state.json"

    first = switch.update(False, "第一轮不达标")
    assert first.consecutive_failures == 1
    assert first.semantic_clause_mode == SEMANTIC_MODE_NORMAL  # 单轮不达标不触发

    second = switch.update(False, "第二轮不达标")
    assert second.consecutive_failures == 2
    assert second.semantic_clause_mode == SEMANTIC_MODE_ALL_MANUAL  # 连续两轮 → 降级

    # 降级状态进数据侧状态文件（批次摘要 / 托盘徽标消费）
    assert state_path.exists()
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert payload["consecutive_failures"] == 2
    assert payload["semantic_clause_mode"] == "all_manual"
    assert payload["last_check_passed"] is False
    assert len(payload["history"]) == 2

    # 第三轮仍不达标：滞回维持降级
    third = switch.update(False, "第三轮不达标")
    assert third.consecutive_failures == 3
    assert third.semantic_clause_mode == SEMANTIC_MODE_ALL_MANUAL


def test_demotion_not_triggered_when_passing(tmp_path):
    """达标时降级不触发：计数器清零、模式回 normal（即使此前已降级）。"""
    switch = DemotionSwitch(tmp_path / "demotion_state.json")
    switch.update(False, "第一轮不达标")
    switch.update(False, "第二轮不达标 → 已降级")
    state = switch.load()
    assert state.semantic_clause_mode == SEMANTIC_MODE_ALL_MANUAL

    # 某轮达标 → 清零 + 回 normal（降级不触发）
    after_pass = switch.update(True, "达标轮")
    assert after_pass.consecutive_failures == 0
    assert after_pass.semantic_clause_mode == SEMANTIC_MODE_NORMAL
    assert after_pass.last_check_passed is True

    payload = json.loads((tmp_path / "demotion_state.json").read_text(encoding="utf-8"))
    assert payload["semantic_clause_mode"] == "normal"


def test_demotion_counter_reset_logic(tmp_path):
    """计数器清零逻辑：不达标→达标→不达标 序列下计数从 1 重新起算。"""
    switch = DemotionSwitch(tmp_path / "demotion_state.json")
    switch.update(False, "f1")  # 1
    switch.update(False, "f2")  # 2 → all_manual
    switch.update(True, "p")    # 0 → normal
    state = switch.update(False, "f3")  # 1 → normal（未达连续两轮）
    assert state.consecutive_failures == 1
    assert state.semantic_clause_mode == SEMANTIC_MODE_NORMAL
    state = switch.update(False, "f4")  # 2 → all_manual
    assert state.consecutive_failures == 2
    assert state.semantic_clause_mode == SEMANTIC_MODE_ALL_MANUAL


def test_demotion_state_file_default_path_and_reset(tmp_path):
    """状态文件路径可注入；reset 清空计数与模式。"""
    switch = DemotionSwitch(tmp_path / "state.json")
    switch.update(False)
    switch.update(False)
    assert switch.load().semantic_clause_mode == SEMANTIC_MODE_ALL_MANUAL
    reset = switch.reset()
    assert reset.consecutive_failures == 0
    assert reset.semantic_clause_mode == SEMANTIC_MODE_NORMAL
    assert switch.load().consecutive_failures == 0


def test_demotion_consume_real_threshold_result(tmp_path):
    """降级开关消费真实门槛检查结果（任务 9 同一口径函数 → 开关）。"""
    switch = DemotionSwitch(tmp_path / "demotion_state.json")
    # 真实金标准达标 → 不降级
    report = run_matrix()
    state = switch.update(report.check.passed, "真实对拍门槛检查")
    assert state.semantic_clause_mode == SEMANTIC_MODE_NORMAL
    assert state.consecutive_failures == 0


# ---------------------------------------------------------------------------
# 4. 跨版本对比能标出变差条款
# ---------------------------------------------------------------------------


def _snapshot(label: str, version: str, clause_stats: dict, overall_reject: float = 0.0) -> VersionSnapshot:
    per_clause = {}
    for code, (tp, fp, fn, misjudges) in clause_stats.items():
        per_clause[code] = SubsetMetrics(
            scope=code, case_count=tp + fp + fn, confusion={}, tp=tp, fp=fp, fn=fn,
            precision=tp / (tp + fp) if (tp + fp) else None,
            recall=tp / (tp + fn) if (tp + fn) else None,
            reject_rate=overall_reject, pending_rate_raw=0.0,
            correct_refusals=0, misjudges=misjudges,
        )
    tp_total = sum(s[0] for s in clause_stats.values())
    fp_total = sum(s[1] for s in clause_stats.values())
    fn_total = sum(s[2] for s in clause_stats.values())
    overall = SubsetMetrics(
        scope="整体", case_count=tp_total + fp_total + fn_total, confusion={},
        tp=tp_total, fp=fp_total, fn=fn_total,
        precision=tp_total / (tp_total + fp_total) if (tp_total + fp_total) else None,
        recall=tp_total / (tp_total + fn_total) if (tp_total + fn_total) else None,
        reject_rate=overall_reject, pending_rate_raw=0.0,
        correct_refusals=0, misjudges=sum(s[3] for s in clause_stats.values()),
    )
    return VersionSnapshot(version_label=label, rule_set_version=version, overall=overall, per_clause=per_clause)


def test_cross_version_comparison_marks_worsened_clause():
    """连续两版并排对比：变差条款显式标出并说明在哪个条款上。"""
    previous = _snapshot("v1", "v1-1111", {
        "CS-R01": (30, 0, 0, 0), "CS-R02": (8, 0, 0, 0), "CS-R09": (6, 0, 0, 0),
    })
    current = _snapshot("v2", "v1-2222", {
        "CS-R01": (20, 10, 10, 20),  # 变差：阈值修订后大量误判
        "CS-R02": (8, 0, 0, 0),       # 不变
        "CS-R09": (6, 0, 0, 0),       # 不变
    })
    comparison = compare_snapshots(previous, current)
    assert comparison["worsened"] is True
    assert "CS-R01" in comparison["degraded_scopes"]
    assert "整体" in comparison["degraded_scopes"]
    assert "CS-R02" not in comparison["degraded_scopes"]
    assert "CS-R09" not in comparison["degraded_scopes"]

    md = render_comparison_markdown(comparison)
    assert "指标变差显式标出" in md and "变差" in md
    assert "CS-R01" in md
    delta = comparison["scopes"]["CS-R01"]
    assert delta.degraded is True
    assert delta.precision_delta is not None and delta.precision_delta < 0
    assert delta.misjudge_delta == 20


def test_cross_version_comparison_reject_rate_increase_flagged():
    """拒判率上升也标变差（门槛口径恶化）。"""
    previous = _snapshot("v1", "v1-1111", {"CS-R01": (10, 0, 0, 0)}, overall_reject=0.0)
    current = _snapshot("v2", "v1-2222", {"CS-R01": (10, 0, 0, 0)}, overall_reject=0.2)
    comparison = compare_snapshots(previous, current)
    assert comparison["worsened"] is True
    delta = comparison["scopes"]["CS-R01"]
    assert any("拒判率上升" in reason for reason in delta.degraded_reasons)


def test_cross_version_report_written_to_disk(tmp_path):
    """对比报告可落盘（reports/gold-matrix-v<N>.md 形态），结构可回归。"""
    previous = _snapshot("v1", "v1-1111", {"CS-R01": (10, 0, 0, 0)})
    current = _snapshot("v2", "v1-2222", {"CS-R01": (10, 0, 0, 0)})
    comparison = compare_snapshots(previous, current)
    md = render_comparison_markdown(comparison)
    path = tmp_path / "gold-matrix-v2.md"
    path.write_text(md, encoding="utf-8")
    assert path.exists()
    assert "v1-1111" in path.read_text(encoding="utf-8")
    assert "本版指标无变差" in path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 归因分布消费（任务 33/34 衔接：门槛不达标 → 归因 → 修订建议）
# ---------------------------------------------------------------------------


def test_attribution_distribution_feeds_threshold_failure():
    """门槛不达标时归因分布可统计（四类判据齐备）。"""
    matches = [
        _match("D-1", "达标", "不达标", observed_count=1, threshold=2),   # 算子边界
        _match("D-2", "不达标", "待人工", reason_code="E_LEVEL_UNREGISTERED"),  # 口径缺失
        _match("D-3", "达标", "待人工", reason_code="E_RECORD_UNATTRIBUTABLE"),  # 条款理解
        _match("D-4", "待人工", "达标"),  # 标注存疑
    ]
    dist = attribution_distribution(matches)
    assert dist[ATTR_OPERATOR_BOUNDARY] == 1
    assert dist[ATTR_CALIBER_MISSING] == 1
    assert dist[ATTR_CLAUSE_INTERPRETATION] == 1
    assert dist[ATTR_ANNOTATION_DOUBT] == 1
    metrics = compute_metrics("构造", matches)
    assert check_thresholds(matches, metrics).passed is False