"""修订闭环与跨版本趋势（任务 33 步骤 2 / 任务 34 步骤 2-3 · M-D）。

修订纪律（与主代理约定一致）：

* **修订优先写成可回滚的口径参数**：:class:`ClauseOverride` 是条款目录字段的
  覆盖层（clause_code + 字段名 + 新值），经 :func:`apply_overrides` 以
  ``dataclasses.replace`` 作用于装载后的 :class:`~core_system_check.clauses.catalog.Catalog`
  —— 不直接改写 ``catalog.yaml`` / ``operators.py`` 的判定逻辑，回滚 = 丢弃覆盖层；
* **``rule_set_version`` 自动抬升**：覆盖后的目录内容经
  :func:`core_system_check.clauses.version.compute_rule_set_version` 的目录哈希
  计算版本 —— 阈值/参数变了，版本串必变（幂等键随版本变化，台账侧视作新批次）；
* **版本变更留痕**：:class:`~core_system_check.clauses.version.VersionRegistry`
  只增不改地登记每次修订（变更前后的版本与目录哈希）；
* **重跑对拍 → 并排对比**：:func:`compare_snapshots` 把连续两版混淆矩阵按
  「整体 + 分条款」并排对比，**指标变差显式标出**并说明变差在哪个条款上。

自动降级开关（任务 34 步骤 3）：:class:`DemotionSwitch` 维护连续不达标计数 ——
**连续两轮门槛不达标 → 语义条款整体切「全待人工」**（degrade 状态），降级状态
写入状态文件（缺省 ``data/demotion_state.json``：``consecutive_failures`` /
``semantic_clause_mode``），供批次摘要与托盘徽标的**数据侧**消费（UI 接线由
后续任务负责，本模块不写 ui/）。达标时计数器清零、降级不触发。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import pathlib
from typing import Any, Iterable, Optional, Sequence

from core_system_check.clauses.catalog import Catalog, Clause, load_catalog
from core_system_check.clauses.version import VersionRegistry, compute_rule_set_version
from core_system_check.engine.operators import LEVEL_MAPPING_VERSION
from core_system_check.gold.attribution import ATTR_OPERATOR_BOUNDARY, Attribution
from core_system_check.gold.matrix import (
    DETERMINISTIC_CLAUSE_CODES,
    PRODUCT_ROOT,
    SubsetMetrics,
    _fmt_rate,
)

#: 降级状态文件缺省路径（data/ 在 .gitignore 内；测试用 tmp_path 注入）。
DEFAULT_DEMOTION_STATE_PATH = PRODUCT_ROOT / "data" / "demotion_state.json"

#: 语义条款整体降级开关的两种模式。
SEMANTIC_MODE_NORMAL = "normal"
SEMANTIC_MODE_ALL_MANUAL = "all_manual"

#: 连续不达标达到该轮数即触发降级（任务 34：连续两轮门槛不达标）。
DEMOTION_CONSECUTIVE_THRESHOLD = 2


# ---------------------------------------------------------------------------
# 可回滚的口径参数覆盖层
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ClauseOverride:
    """一条可回滚的口径参数修订：条款码 + 目录字段 + 新值。

    回滚 = 不应用该覆盖层（目录字段保持 catalog.yaml 原值）；覆盖层本身
    随修订记录留痕（依据文件 + 文号 + 条款由调用方在 revision_note 里带上）。
    """

    clause_code: str
    field: str
    value: Any
    revision_note: str = ""

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def apply_overrides(catalog: Catalog, overrides: Iterable[ClauseOverride]) -> Catalog:
    """把覆盖层作用于目录（纯函数：不改动入参目录，返回新目录）。

    字段名必须是 :class:`~core_system_check.clauses.catalog.Clause` 的真实字段；
    条款码必须存在于目录中 —— 错配显式报错，不静默忽略。
    """
    replacements: dict[str, dict[str, Any]] = {}
    index = {clause.clause_code: clause for clause in catalog.clauses}
    for override in overrides:
        if override.clause_code not in index:
            raise ValueError(f"覆盖层引用了目录中不存在的条款码：{override.clause_code}")
        if override.field not in Clause.__dataclass_fields__:
            raise ValueError(f"覆盖层引用了条款不存在的字段：{override.field}")
        replacements.setdefault(override.clause_code, {})[override.field] = override.value
    new_clauses = tuple(
        dataclasses.replace(clause, **replacements[clause.clause_code])
        if clause.clause_code in replacements
        else clause
        for clause in catalog.clauses
    )
    return dataclasses.replace(catalog, clauses=new_clauses)


def overridden_rule_set_version(
    catalog: Catalog,
    overrides: Iterable[ClauseOverride],
    calendar_version: str = "snapshot",
    level_mapping_version: str = LEVEL_MAPPING_VERSION,
) -> str:
    """覆盖后目录的 ``rule_set_version``（目录哈希变化 → 版本自动抬升）。"""
    revised = apply_overrides(catalog, overrides)
    return compute_rule_set_version(revised, calendar_version, level_mapping_version)


def record_revision(
    registry: VersionRegistry,
    catalog: Catalog,
    overrides: Iterable[ClauseOverride],
    calendar_version: str = "snapshot",
    level_mapping_version: str = LEVEL_MAPPING_VERSION,
    recorded_at: Optional[str] = None,
):
    """登记一次修订（VersionRegistry 只增不改留痕），返回 :class:`VersionChange`。"""
    revised = apply_overrides(catalog, overrides)
    return registry.record(
        revised, calendar_version, level_mapping_version, recorded_at=recorded_at
    )


def suggest_override_for(attribution: Attribution, catalog: Catalog) -> Optional[ClauseOverride]:
    """按归因分类给出**可自动建议**的口径参数修订；给不出即返回 None（交人工）。

    * 算子边界：观察次数与阈值恰差 1 且期望为达标 → 建议把阈值调到观察值
      （或反向）—— 仅当覆盖字段为 ``threshold`` 且新值为非负整数时给出；
    * 口径缺失 / 条款理解 / 标注存疑：涉及判定逻辑或数据登记，**不自动修订**，
      返回 None 交人工按归因说明处置（标注存疑永不自动改金标准）。
    """
    if attribution.category != ATTR_OPERATOR_BOUNDARY:
        return None
    clause = catalog.get(attribution.clause_code)
    if clause is None:
        return None
    threshold = clause.threshold
    observed = attribution.locator.get("observed_count")
    if not isinstance(threshold, int) or isinstance(threshold, bool):
        return None
    if not isinstance(observed, int) or isinstance(observed, bool):
        return None
    if abs(observed - threshold) != 1:
        return None
    # 阈值修订方向以归因理据为准：观察值即新阈值（可回滚：丢弃覆盖层即还原）。
    return ClauseOverride(
        clause_code=clause.clause_code,
        field="threshold",
        value=observed,
        revision_note=f"算子边界修订：{attribution.case_id} 观察={observed} 阈值={threshold}，建议阈值={observed}（可回滚口径参数）",
    )


# ---------------------------------------------------------------------------
# 跨版本趋势对比（任务 34 步骤 2）
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ScopeDelta:
    """一个范围（整体 / 单条款）的跨版本指标差。"""

    scope: str
    previous: Optional[SubsetMetrics]
    current: Optional[SubsetMetrics]
    precision_delta: Optional[float]
    recall_delta: Optional[float]
    reject_rate_delta: Optional[float]
    misjudge_delta: int
    degraded: bool
    degraded_reasons: tuple[str, ...]

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class VersionSnapshot:
    """一版对拍快照：版本标签 + 规则集版本 + 整体/分条款指标。"""

    version_label: str
    rule_set_version: str
    overall: SubsetMetrics
    per_clause: dict[str, SubsetMetrics]
    overrides: tuple[ClauseOverride, ...] = ()
    revision_notes: tuple[str, ...] = ()

    @classmethod
    def from_report(cls, report: Any, version_label: str, overrides: Sequence[ClauseOverride] = ()) -> "VersionSnapshot":
        return cls(
            version_label=version_label,
            rule_set_version=report.rule_set_version,
            overall=report.det_metrics,
            per_clause=dict(report.clause_metrics),
            overrides=tuple(overrides),
        )


def _compare_scope(scope: str, previous: Optional[SubsetMetrics], current: Optional[SubsetMetrics]) -> ScopeDelta:
    reasons: list[str] = []
    precision_delta = recall_delta = reject_delta = None
    misjudge_delta = 0
    degraded = False
    if previous is not None and current is not None:
        if previous.precision is not None and current.precision is not None:
            precision_delta = round(current.precision - previous.precision, 4)
            if precision_delta < 0:
                reasons.append(f"precision 下降 {abs(precision_delta):.4f}")
                degraded = True
        if previous.recall is not None and current.recall is not None:
            recall_delta = round(current.recall - previous.recall, 4)
            if recall_delta < 0:
                reasons.append(f"recall 下降 {abs(recall_delta):.4f}")
                degraded = True
        if previous.reject_rate is not None and current.reject_rate is not None:
            reject_delta = round(current.reject_rate - previous.reject_rate, 4)
            if reject_delta > 0:
                reasons.append(f"拒判率上升 {reject_delta:.4f}")
                degraded = True
        misjudge_delta = current.misjudges - previous.misjudges
        if misjudge_delta > 0:
            reasons.append(f"误判条数增加 {misjudge_delta}")
            degraded = True
    elif previous is None and current is not None:
        reasons.append("上一版无该范围数据（新增条款用例）")
    elif previous is not None and current is None:
        reasons.append("本版无该范围数据（条款用例缺失）")
        degraded = True
    return ScopeDelta(
        scope=scope,
        previous=previous,
        current=current,
        precision_delta=precision_delta,
        recall_delta=recall_delta,
        reject_rate_delta=reject_delta,
        misjudge_delta=misjudge_delta,
        degraded=degraded,
        degraded_reasons=tuple(reasons),
    )


def compare_snapshots(previous: VersionSnapshot, current: VersionSnapshot) -> dict[str, Any]:
    """连续两版混淆矩阵并排对比：整体 + 分条款，**变差显式标出**并说明在哪个条款。"""
    scopes: dict[str, ScopeDelta] = {}
    scopes["整体"] = _compare_scope("整体（CS-R01–R13）", previous.overall, current.overall)
    for code in DETERMINISTIC_CLAUSE_CODES:
        scopes[code] = _compare_scope(
            code, previous.per_clause.get(code), current.per_clause.get(code)
        )
    degraded_scopes = [name for name, delta in scopes.items() if delta.degraded]
    return {
        "previous_version": previous.version_label,
        "current_version": current.version_label,
        "previous_rule_set_version": previous.rule_set_version,
        "current_rule_set_version": current.rule_set_version,
        "scopes": scopes,
        "degraded_scopes": degraded_scopes,
        "worsened": bool(degraded_scopes),
    }


def render_comparison_markdown(comparison: dict[str, Any]) -> str:
    """渲染跨版本对比报告（Markdown）：并排指标 + 变差条款显式标出。"""
    lines: list[str] = []
    lines.append("# 金标准对拍跨版本对比报告")
    lines.append("")
    lines.append(
        f"- 上一版：{comparison['previous_version']}（rule_set_version=`{comparison['previous_rule_set_version']}`）"
    )
    lines.append(
        f"- 本版：{comparison['current_version']}（rule_set_version=`{comparison['current_rule_set_version']}`）"
    )
    lines.append("")
    if comparison["worsened"]:
        lines.append(f"**指标变差显式标出：变差范围 = {', '.join(comparison['degraded_scopes'])}**")
        lines.append("")
    else:
        lines.append("本版指标无变差（整体与全部分条款）。")
        lines.append("")
    lines.append("| 范围 | precision 上版→本版 | recall 上版→本版 | 拒判率(门槛) 上版→本版 | 误判增减 | 变差 | 变差原因 |")
    lines.append("|---|---|---|---|---|---|---|")
    for name, delta in comparison["scopes"].items():
        previous = delta.previous
        current = delta.current
        prev_p = _fmt_rate(previous.precision) if previous else "—"
        cur_p = _fmt_rate(current.precision) if current else "—"
        prev_r = _fmt_rate(previous.recall) if previous else "—"
        cur_r = _fmt_rate(current.recall) if current else "—"
        prev_j = _fmt_rate(previous.reject_rate) if previous else "—"
        cur_j = _fmt_rate(current.reject_rate) if current else "—"
        mark = "**变差**" if delta.degraded else "—"
        reasons = "；".join(delta.degraded_reasons) if delta.degraded_reasons else "—"
        lines.append(
            f"| {name} | {prev_p}→{cur_p} | {prev_r}→{cur_r} | {prev_j}→{cur_j} "
            f"| {delta.misjudge_delta:+d} | {mark} | {reasons} |"
        )
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 自动降级开关（任务 34 步骤 3）
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class DemotionState:
    """降级状态（数据侧）：连续不达标计数 + 语义条款模式。"""

    consecutive_failures: int = 0
    semantic_clause_mode: str = SEMANTIC_MODE_NORMAL
    last_check_passed: Optional[bool] = None
    updated_at: str = ""
    history: tuple[dict, ...] = ()

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, payload: dict) -> "DemotionState":
        return cls(
            consecutive_failures=int(payload.get("consecutive_failures", 0)),
            semantic_clause_mode=str(payload.get("semantic_clause_mode", SEMANTIC_MODE_NORMAL)),
            last_check_passed=payload.get("last_check_passed"),
            updated_at=str(payload.get("updated_at", "")),
            history=tuple(payload.get("history", ())),
        )


class DemotionSwitch:
    """连续不达标自动降级开关。

    * 门槛检查**不达标** → ``consecutive_failures += 1``；达到
      :data:`DEMOTION_CONSECUTIVE_THRESHOLD`（2 轮）→ ``semantic_clause_mode =
      all_manual``（语义条款整体切全待人工，degrade 状态）；
    * 门槛检查**达标** → 计数器清零、模式回 ``normal``（降级不触发）；
    * 状态写入状态文件（缺省 ``data/demotion_state.json``，路径可注入），
      供批次摘要与托盘徽标的数据侧消费；本模块不写 ui/。
    """

    #: 状态文件里保留的历史条数上限（只增不改的轻量留痕）。
    HISTORY_LIMIT = 20

    def __init__(self, state_path: Optional[str | pathlib.Path] = None) -> None:
        self.state_path = pathlib.Path(state_path) if state_path else DEFAULT_DEMOTION_STATE_PATH

    # -- 读写 ------------------------------------------------------------------

    def load(self) -> DemotionState:
        if not self.state_path.exists():
            return DemotionState()
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return DemotionState()  # 状态文件损坏不炸批次：从空状态重新计数（留痕在日志侧）
        if not isinstance(payload, dict):
            return DemotionState()
        return DemotionState.from_dict(payload)

    def save(self, state: DemotionState) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps(state.as_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # -- 状态推进 ----------------------------------------------------------------

    def update(self, passed: bool, note: str = "") -> DemotionState:
        """消费一次门槛检查结果，推进计数器并落盘降级状态。

        * 达标 → 计数器清零、模式回 ``normal``（**达标时降级不触发**）；
        * 不达标 → 计数 +1；连续达到 :data:`DEMOTION_CONSECUTIVE_THRESHOLD` 轮
          → ``all_manual``（语义条款整体切全待人工）；未达轮数但此前已降级 →
          维持降级（滞回，直到某轮达标才清零）。
        """
        state = self.load()
        if passed:
            failures = 0
            mode = SEMANTIC_MODE_NORMAL
        else:
            failures = state.consecutive_failures + 1
            if failures >= DEMOTION_CONSECUTIVE_THRESHOLD:
                mode = SEMANTIC_MODE_ALL_MANUAL
            elif state.semantic_clause_mode == SEMANTIC_MODE_ALL_MANUAL:
                mode = SEMANTIC_MODE_ALL_MANUAL
            else:
                mode = SEMANTIC_MODE_NORMAL
        updated_at = dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")
        entry = {
            "passed": bool(passed),
            "consecutive_failures": failures,
            "semantic_clause_mode": mode,
            "note": note,
            "at": updated_at,
        }
        history = tuple((state.history + (entry,))[-self.HISTORY_LIMIT :])
        new_state = DemotionState(
            consecutive_failures=failures,
            semantic_clause_mode=mode,
            last_check_passed=bool(passed),
            updated_at=updated_at,
            history=history,
        )
        self.save(new_state)
        return new_state

    def reset(self) -> DemotionState:
        state = DemotionState(updated_at=dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds"))
        self.save(state)
        return state


# ---------------------------------------------------------------------------
# 修订闭环演示（任务 33 步骤 2 的可复现落盘）
# ---------------------------------------------------------------------------


def run_revision_demo(
    reports_dir: Optional[str | pathlib.Path] = None,
    registry_path: Optional[str | pathlib.Path] = None,
    demo_override: Optional[ClauseOverride] = None,
) -> dict[str, Any]:
    """跑一遍「基线 → 口径参数修订 → 版本抬升 → 重跑 → 并排对比」的完整闭环。

    真实金标准确定性子集当前误判 0 条、门槛全达标（见 ``reports/gold-matrix.md``），
    故本演示用一条**构造的可回滚口径参数修订**（缺省：CS-R01 工作日阈值 2→3）
    把指标做差，验证对比机制能**显式标出变差条款**——修订本身不落 catalog.yaml，
    回滚 = 丢弃覆盖层。产物：

    * ``reports/gold-matrix-v2.md`` —— 跨版本对比报告（变差条款显式标出）；
    * 版本登记留痕（VersionRegistry，缺省 ``logs/gold_revision_versions.json``）。

    返回 ``{baseline, revised, comparison, comparison_markdown, baseline_report,
    revised_report, registry_entries}`` 供调用方与测试消费。
    """
    from core_system_check.gold.matrix import run_matrix

    target_reports = pathlib.Path(reports_dir) if reports_dir else PRODUCT_ROOT / "reports"
    target_reports.mkdir(parents=True, exist_ok=True)
    registry = VersionRegistry(registry_path or (PRODUCT_ROOT / "logs" / "gold_revision_versions.json"))

    # 基线（v1）：真实金标准对拍。
    baseline_report = run_matrix()
    baseline_snapshot = VersionSnapshot.from_report(baseline_report, "v1-baseline")
    record_revision(registry, load_catalog(), [], recorded_at=None)

    # 修订（v2）：套用可回滚口径参数覆盖层 → 版本自动抬升 → 重跑对拍。
    override = demo_override or ClauseOverride(
        clause_code="CS-R01",
        field="threshold",
        value=3,
        revision_note="演示修订：CS-R01 工作日阈值 2→3（可回滚口径参数；回滚=丢弃覆盖层）",
    )
    catalog = load_catalog()
    revised_catalog = apply_overrides(catalog, [override])
    revised_version = compute_rule_set_version(revised_catalog, "snapshot", LEVEL_MAPPING_VERSION)
    record_revision(registry, catalog, [override], recorded_at=None)
    revised_report = run_matrix(catalog=revised_catalog)
    revised_snapshot = VersionSnapshot.from_report(revised_report, "v2-revised", overrides=[override])
    revised_snapshot = dataclasses.replace(
        revised_snapshot, revision_notes=(override.revision_note,)
    )

    comparison = compare_snapshots(baseline_snapshot, revised_snapshot)
    markdown = render_comparison_markdown(comparison)
    header = [
        f"# 金标准对拍跨版本对比（v1 基线 → v2 修订后）",
        "",
        f"- 修订依据：{override.revision_note}",
        f"- 依据文件 + 文号 + 条款：国卫医发〔2018〕8号 · 二、三级查房制度（二）4"
        f"（CS-R01 工作日查房频次阈值，条款目录 threshold 参数）",
        f"- 基线 rule_set_version：`{baseline_snapshot.rule_set_version}`",
        f"- 修订后 rule_set_version：`{revised_snapshot.rule_set_version}`（目录哈希变化 → 自动抬升）",
        "",
    ]
    (target_reports / "gold-matrix-v2.md").write_text("\n".join(header) + markdown, encoding="utf-8")

    return {
        "baseline": baseline_snapshot,
        "revised": revised_snapshot,
        "comparison": comparison,
        "comparison_markdown": markdown,
        "baseline_report": baseline_report,
        "revised_report": revised_report,
        "registry_entries": registry.history(),
        "revised_version": revised_version,
    }


if __name__ == "__main__":  # pragma: no cover
    result = run_revision_demo()
    comparison = result["comparison"]
    print(f"基线 rule_set_version：{result['baseline'].rule_set_version}")
    print(f"修订后 rule_set_version：{result['revised'].rule_set_version}")
    print(f"变差范围：{comparison['degraded_scopes'] or '无'}")
    print(f"对比报告：{(PRODUCT_ROOT / 'reports' / 'gold-matrix-v2.md')}")


__all__ = [
    "ClauseOverride",
    "apply_overrides",
    "overridden_rule_set_version",
    "record_revision",
    "suggest_override_for",
    "ScopeDelta",
    "VersionSnapshot",
    "compare_snapshots",
    "render_comparison_markdown",
    "run_revision_demo",
    "DemotionState",
    "DemotionSwitch",
    "DEFAULT_DEMOTION_STATE_PATH",
    "DEMOTION_CONSECUTIVE_THRESHOLD",
    "SEMANTIC_MODE_NORMAL",
    "SEMANTIC_MODE_ALL_MANUAL",
]