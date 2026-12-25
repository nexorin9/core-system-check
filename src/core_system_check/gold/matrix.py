"""金标准对拍运行器（任务 9 · M-D 金标准对拍首轮）。

**先证明判得对，再谈界面。** 本模块把 ``tests/gold/cases/*.json`` 的人工标注用例
逐例喂给 :func:`core_system_check.engine.pipeline.run_case`，比对期望结论与判定行，
产出确定性子集的 precision / recall / 拒判率三数、4×4 混淆矩阵与误判清单，
落盘 ``reports/gold-matrix.md`` 与 ``reports/gold-matrix.csv``。

对拍口径（写死，报告与代码注释同源；任务 34 的门槛断言消费同一口径函数）：

* **确定性子集** = ``clause_code ∈ CS-R01…CS-R13`` 的用例。CS-R14（语义条款）
  用例**单独列出、不进确定性子集门槛计算**：未注入语义判定器时 CS-R14 按
  ``E_SEMANTIC_UNAVAILABLE`` 诚实降级为全待人工，正样本期望达标的用例会因此
  「不符合」——那是降级口径的如实反映，不是判定内核的误判。语义通道的对拍
  另见 ``reports/semantic-replay.md``（小样本、协议替身，**不与本报告混算**）。
* **匹配规则**：拒判行（``clause_code=""``，解析/绑定/冲突拒判的记录无法归属
  单一具体条款）按 ``subject_id`` / evidence 的 ``record_id``（或 ``operation_no``）
  匹配判定对象；非拒判行先按 ``clause_code == 用例条款`` 过滤，再按判定对象
  覆盖（subject_id / evidence.record_id / 排班证据）匹配。``decision_path``
  止于拒判节点，可核对拒判位置。
* **precision** = TP /（实际给出确定结论 [达标/不达标] 的用例数）。
* **recall** = TP /（期望为确定结论 [达标/不达标] 的用例数）。
* **TP** = 期望与实际一致、且两者都 ∈ {达标, 不达标} 的用例数。
* **拒判率（门槛口径）** =（实际=待人工 且 期望≠待人工）/ 确定性子集总用例数。
  只计「该判而拒判」。**负样本「应判不出 / 应拒绝」类的待人工是正确拒判** ——
  「显式拒判优于误判」，那是内核按设计工作的证据，不计入拒判率分子，也不进
  误判清单（口径在报告「对拍口径」一节同步写死）。
* **待人工率（原始描述口径）** = 全部实际=待人工 / 总用例数。金标准夹具刻意
  ≥50% 负样本、其中大量「设计上不可判」，该数反映夹具构成而非内核缺陷，
  仅随报告如实披露，不作门槛。
* **门槛（spec.md §6 写死）**：precision ≥ 0.90、recall ≥ 0.85、拒判率 ≤ 15%。
  超过 15% 拒判空间意味着判定内核不得进入批量运行。

数据集隔离（任务 35）：跑门槛的用例集合**只从 ``tests/gold/`` 读** ——
:func:`load_matrix_cases` 带路径白名单（必须位于产品目录 ``tests/gold`` 内，
且用例号必须为 ``GOLD-`` 前缀）；``tests/stress/``（压力集）与 ``tests/scale/``
（规模底座）物理分开，其产物不进混淆矩阵与门槛计算。
"""

from __future__ import annotations

import csv
import dataclasses
import io
import pathlib
from typing import Any, Iterable, Optional, Sequence

from core_system_check.engine.pipeline import PipelineResult, run_case
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    VerdictRow,
)
from core_system_check.gold.schema import GoldCase, load_gold_cases

PRODUCT_ROOT = pathlib.Path(__file__).resolve().parents[3]
DEFAULT_GOLD_DIR = PRODUCT_ROOT / "tests" / "gold"
DEFAULT_REPORTS_DIR = PRODUCT_ROOT / "reports"

#: 确定性子集条款（CS-R01…CS-R13）；CS-R14 为语义条款，单独列出。
DETERMINISTIC_CLAUSE_CODES: tuple[str, ...] = tuple(f"CS-R{i:02d}" for i in range(1, 14))
SEMANTIC_CLAUSE_CODE = "CS-R14"

#: 门槛（spec.md §6 写死，不得调口径凑数）。
PRECISION_MIN = 0.90
RECALL_MIN = 0.85
REJECT_RATE_MAX = 0.15

#: 金标准用例号前缀（隔离断言：压力集 / 规模集编号不得混入）。
GOLD_CASE_PREFIX = "GOLD-"

#: 判定行证据里「排班行证据」的文本标记（日频次算子 0 次查房时生成）。
ROSTER_EVIDENCE_MARK = "排班"


class GoldMatrixError(ValueError):
    """对拍运行器的输入不合规（路径越界 / 用例号混入非金标准来源）。"""


# ---------------------------------------------------------------------------
# 加载（路径白名单：只从 tests/gold/ 读）
# ---------------------------------------------------------------------------


def _assert_gold_directory(directory: pathlib.Path) -> pathlib.Path:
    """路径白名单：对拍加载器只接受产品目录 ``tests/gold`` 内的路径。

    ``tests/stress/``（压力集）与 ``tests/scale/``（规模底座）物理分开，
    其用例不得进入门槛计算 —— 在这里直接拒绝，而不是等到比对阶段才发现。
    """
    resolved = directory.resolve()
    gold_root = (PRODUCT_ROOT / "tests" / "gold").resolve()
    forbidden = {
        (PRODUCT_ROOT / "tests" / "stress").resolve(),
        (PRODUCT_ROOT / "tests" / "scale").resolve(),
    }
    if resolved in forbidden:
        raise GoldMatrixError(
            f"对拍加载器拒绝读取 {resolved}：门槛用例集合只从 tests/gold/ 读，"
            f"压力集 / 规模集与金标准物理分开"
        )
    if gold_root not in resolved.parents and resolved != gold_root:
        raise GoldMatrixError(
            f"对拍加载器拒绝读取 {resolved}：不在金标准目录 {gold_root} 之内（路径白名单）"
        )
    return resolved


def load_matrix_cases(gold_dir: Optional[str | pathlib.Path] = None) -> list[GoldCase]:
    """加载金标准用例（仅 ``tests/gold/cases/*.json``，经 schema 全量校验）。

    双重隔离断言：① 目录路径白名单（见 :func:`_assert_gold_directory`）；
    ② 用例号必须为 ``GOLD-`` 前缀（压力集用 ``STRESS-``、规模集用 ``SYN`` 前缀，
    混入即报错）。
    """
    directory = _assert_gold_directory(pathlib.Path(gold_dir or DEFAULT_GOLD_DIR))
    cases = load_gold_cases(directory)
    bad = [case.case_id for case in cases if not case.case_id.startswith(GOLD_CASE_PREFIX)]
    if bad:
        raise GoldMatrixError(f"金标准目录混入非 GOLD- 前缀用例：{bad}")
    return cases


def split_subsets(cases: Iterable[GoldCase]) -> tuple[list[GoldCase], list[GoldCase]]:
    """按条款切分：确定性子集（CS-R01…R13）与语义子集（CS-R14）。"""
    cases = list(cases)
    det = [case for case in cases if case.clause_code in DETERMINISTIC_CLAUSE_CODES]
    sem = [case for case in cases if case.clause_code == SEMANTIC_CLAUSE_CODE]
    other = [case for case in cases if case.clause_code not in DETERMINISTIC_CLAUSE_CODES and case.clause_code != SEMANTIC_CLAUSE_CODE]
    if other:  # 目录出现契约之外的条款码 → 显式报错，不静默丢弃
        raise GoldMatrixError(f"金标准用例出现未登记条款码：{sorted({c.clause_code for c in other})}")
    return det, sem


# ---------------------------------------------------------------------------
# 判定对象锚点与覆盖匹配
# ---------------------------------------------------------------------------


def build_subject_anchors(case: GoldCase) -> tuple[set[str], set[str], dict[str, str]]:
    """构造用例的判定对象锚点。

    返回 ``(期望记录号集合, 扩展锚点集合, 记录号→手术编号映射)``：

    * 期望记录号 = ``expected_evidence.must_include_record_ids``；
    * 扩展锚点 = 期望记录号 ∪ 这些记录携带的 ``operation_no`` ∪
      ``input.operations`` 的全部手术编号 —— 手术级判定行（CS-R05 / CS-R10）的
      ``subject_id`` 是 ``operation_no``，而金标准期望证据可能指向关联的手术记录
      （如 GOLD-S5-007 的急诊手术豁免），需要经 ``operation_no`` 桥接；
    * 记录号→手术编号映射供证据核对使用。
    """
    ids = set(case.expected_evidence.must_include_record_ids)
    op_map: dict[str, str] = {}
    for rec in case.input.get("records", []):
        rid = str(rec.get("record_id", "")).strip()
        on = str(rec.get("operation_no", "")).strip()
        if rid and on:
            op_map[rid] = on
    expanded = set(ids)
    for rid in ids:
        if rid in op_map:
            expanded.add(op_map[rid])
    for op in case.input.get("operations", []):
        no = str(op.get("operation_no", "")).strip()
        if no:
            expanded.add(no)
    return ids, expanded, op_map


def _has_roster_evidence(row: VerdictRow) -> bool:
    """判定行是否携带排班行证据（0 次查房场景：证据指向排班槽位行）。"""
    for ev in row.evidence:
        if (not ev.record_id) and ev.line_no:
            return True
        if ROSTER_EVIDENCE_MARK in ev.text[:4]:
            return True
    return False


def row_covers_subject(row: VerdictRow, case: GoldCase, expected_ids: set[str], anchors: set[str]) -> bool:
    """判定行是否覆盖用例的判定对象（subject_id / evidence.record_id / 排班证据）。

    拒判行（``clause_code=""``）同样按此匹配：其 ``subject_id`` 即被拒记录的
    ``record_id``（或 ``operation_no``），``decision_path`` 止于拒判节点可核对
    拒判位置 —— 匹配逻辑与测试断言（tests/test_gold_matrix.py）以此为准。
    """
    if row.subject_id and row.subject_id in anchors:
        return True
    for ev in row.evidence:
        if ev.record_id and ev.record_id in anchors:
            return True
    if case.expected_evidence.expect_roster_evidence and _has_roster_evidence(row):
        return True
    return False


# ---------------------------------------------------------------------------
# 单例比对结果
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class CaseMatch:
    """一条金标准用例的对拍结果（差异逐例落盘、可回指 case_id）。"""

    case_id: str
    clause_code: str
    session_id: str
    is_negative: bool
    negative_kind: str
    expected_verdict: str
    actual_verdict: Optional[str]
    matched: bool
    match_tier: str  # "clause" | "reject" | "none"
    reason_code: str = ""
    decision_path: tuple[str, ...] = ()
    operator_params: dict = dataclasses.field(default_factory=dict)
    observed_count: Optional[int] = None
    threshold: Any = None
    basis_ok: Optional[bool] = None  # None = 拒判行无依据归属（N/A）
    evidence_ok: bool = True
    evidence_issues: tuple[str, ...] = ()
    discrepancies: tuple[str, ...] = ()
    ambiguous_rows: int = 0
    rule_set_version: str = ""
    degraded: bool = False

    @property
    def is_misjudge(self) -> bool:
        """是否误判：期望结论与实际结论不一致（含无法定位判定行）。"""
        return not self.matched or self.actual_verdict != self.expected_verdict

    @property
    def is_correct_refusal(self) -> bool:
        """是否正确拒判：负样本「应判不出 / 应拒绝」且期望/实际均为待人工。"""
        return (
            self.is_negative
            and self.negative_kind in ("应判不出", "应拒绝")
            and self.expected_verdict == VERDICT_PENDING
            and self.actual_verdict == VERDICT_PENDING
        )

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def _check_evidence(case: GoldCase, rows: Sequence[VerdictRow], op_map: dict[str, str]) -> tuple[bool, tuple[str, ...]]:
    """比对 ``expected_evidence`` 与判定行证据（对**全部**覆盖行取并集）。

    多组判定行同属一个用例时（如 GOLD-S7-005 的跨年两个 ISO 周），期望证据
    分散在各覆盖行的证据里 —— 取并集核对，不要求单行携带全部证据。
    """
    issues: list[str] = []
    expected_ids = set(case.expected_evidence.must_include_record_ids)
    evidence_record_ids: set[str] = set()
    evidence_texts: list[str] = []
    roster_seen = False
    for row in rows:
        if row.subject_id:
            evidence_record_ids.add(row.subject_id)
        for ev in row.evidence:
            if ev.record_id:
                evidence_record_ids.add(ev.record_id)
            evidence_texts.append(ev.text)
        if _has_roster_evidence(row):
            roster_seen = True
    for rid in sorted(expected_ids):
        if rid in evidence_record_ids:
            continue
        # 手术级判定行：期望记录经 operation_no 桥接到 subject_id 即算覆盖。
        linked_op = op_map.get(rid)
        if linked_op and any(row.subject_id == linked_op for row in rows):
            continue
        issues.append(f"期望证据记录号未出现在判定行证据中：{rid}")
    joined = " | ".join(evidence_texts)
    bodies = {str(rec.get("record_id", "")): str(rec.get("text", "")) for rec in case.input.get("records", [])}
    for fragment in case.expected_evidence.must_include_text:
        if fragment in joined:
            continue
        if any(fragment in bodies.get(rid, "") for rid in expected_ids):
            # 片段在期望记录正文中存在，但未被判定行证据携带：记为差异（非门槛项）。
            issues.append(f"期望证据片段未携带进判定行证据：{fragment}")
            continue
        issues.append(f"期望证据片段不存在于输入记录正文：{fragment}")
    if case.expected_evidence.expect_roster_evidence and not roster_seen:
        issues.append("期望排班行证据，但判定行未携带排班证据")
    return (not issues), tuple(issues)


def match_case(case: GoldCase, result: PipelineResult) -> CaseMatch:
    """逐例比对：经 ``run_case`` 的判定行找出用例判定对象对应的行，比对结论/依据/证据。"""
    expected_ids, anchors, op_map = build_subject_anchors(case)
    clause_rows = [row for row in result.verdict_rows if row.clause_code == case.clause_code]
    reject_rows = [row for row in result.verdict_rows if row.clause_code == ""]

    matching = [row for row in clause_rows if row_covers_subject(row, case, expected_ids, anchors)]
    tier = "clause"
    if not matching:
        matching = [row for row in reject_rows if row_covers_subject(row, case, expected_ids, anchors)]
        tier = "reject"

    verdicts = {row.verdict for row in matching}
    ambiguous = len(verdicts) > 1

    discrepancies: list[str] = []
    if not matching:
        actual: Optional[str] = None
        matched = False
        basis_ok: Optional[bool] = None
        evidence_ok, evidence_issues = False, ("未定位到覆盖用例判定对象的判定行",)
        discrepancies.append("无覆盖行：判定输出与用例判定对象无法匹配")
        reason_code, decision_path, params = "", (), {}
        observed, threshold = None, None
    else:
        row = matching[0]
        actual = row.verdict
        matched = actual == case.expected_verdict
        reason_code = row.reason_code
        decision_path = tuple(row.decision_path)
        params = dict(row.operator_params)
        observed = row.observed_count
        threshold = row.threshold
        if ambiguous:
            discrepancies.append(f"覆盖行结论不一致（{sorted(verdicts)}），取首行核对")
        # 依据比对：拒判行（clause_code=""）无依据归属，记 N/A 而非差异。
        if tier == "clause":
            basis_ok = (
                row.basis_no == case.expected_basis["basis_no"]
                and row.basis_clause == case.expected_basis["basis_clause"]
            )
            if not basis_ok:
                discrepancies.append(
                    f"依据不一致：期望 {case.expected_basis['basis_no']} · {case.expected_basis['basis_clause']}，"
                    f"实际 {row.basis_no} · {row.basis_clause}"
                )
        else:
            basis_ok = None
        evidence_ok, evidence_issues = _check_evidence(case, matching, op_map)
        discrepancies.extend(evidence_issues)

    return CaseMatch(
        case_id=case.case_id,
        clause_code=case.clause_code,
        session_id=case.session_id,
        is_negative=case.is_negative,
        negative_kind=case.negative_kind,
        expected_verdict=case.expected_verdict,
        actual_verdict=actual,
        matched=matched,
        match_tier=tier,
        reason_code=reason_code,
        decision_path=decision_path,
        operator_params=params,
        observed_count=observed,
        threshold=threshold,
        basis_ok=basis_ok,
        evidence_ok=evidence_ok,
        evidence_issues=evidence_issues,
        discrepancies=tuple(discrepancies),
        ambiguous_rows=len(matching),
        rule_set_version=result.rule_set_version,
        degraded=result.degraded,
    )


# ---------------------------------------------------------------------------
# 矩阵指标
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class SubsetMetrics:
    """一个子集（确定性子集 / 语义子集 / 单条款）的对拍指标。"""

    scope: str
    case_count: int
    confusion: dict[tuple[str, str], int]
    tp: int
    fp: int
    fn: int
    precision: Optional[float]
    recall: Optional[float]
    reject_rate: Optional[float]  # 门槛口径：该判而拒判 / 总用例
    pending_rate_raw: Optional[float]  # 原始描述口径：全部待人工 / 总用例
    correct_refusals: int
    misjudges: int

    def as_dict(self) -> dict:
        return {
            "scope": self.scope,
            "case_count": self.case_count,
            "tp": self.tp,
            "fp": self.fp,
            "fn": self.fn,
            "precision": self.precision,
            "recall": self.recall,
            "reject_rate_gate": self.reject_rate,
            "pending_rate_raw": self.pending_rate_raw,
            "correct_refusals": self.correct_refusals,
            "misjudges": self.misjudges,
        }


def compute_metrics(scope: str, matches: Sequence[CaseMatch]) -> SubsetMetrics:
    """按写死口径计算 precision / recall / 拒判率与 4×4 混淆矩阵。"""
    confusion: dict[tuple[str, str], int] = {}
    for match in matches:
        key = (match.expected_verdict, match.actual_verdict or "无判定行")
        confusion[key] = confusion.get(key, 0) + 1

    decided = (VERDICT_PASS, VERDICT_FAIL)
    tp = sum(1 for m in matches if m.matched and m.expected_verdict in decided)
    fp = sum(1 for m in matches if m.actual_verdict in decided and not m.matched)
    fn = sum(1 for m in matches if m.expected_verdict in decided and not m.matched)
    pending_actual = sum(1 for m in matches if m.actual_verdict == VERDICT_PENDING)
    # 门槛口径：实际待人工 且 期望≠待人工（「该判而拒判」）；正确拒判不计入。
    wrongful_refusals = sum(
        1 for m in matches if m.actual_verdict == VERDICT_PENDING and m.expected_verdict != VERDICT_PENDING
    )
    correct_refusals = sum(1 for m in matches if m.is_correct_refusal)
    total = len(matches)

    precision = (tp / (tp + fp)) if (tp + fp) else None
    recall = (tp / (tp + fn)) if (tp + fn) else None
    reject_rate = (wrongful_refusals / total) if total else None
    pending_rate_raw = (pending_actual / total) if total else None
    misjudges = sum(1 for m in matches if m.is_misjudge)

    return SubsetMetrics(
        scope=scope,
        case_count=total,
        confusion=confusion,
        tp=tp,
        fp=fp,
        fn=fn,
        precision=precision,
        recall=recall,
        reject_rate=reject_rate,
        pending_rate_raw=pending_rate_raw,
        correct_refusals=correct_refusals,
        misjudges=misjudges,
    )


#: 混淆矩阵的固定行列序（期望 × 实际）。
CONFUSION_LABELS: tuple[str, ...] = (VERDICT_PASS, VERDICT_FAIL, VERDICT_PENDING, VERDICT_EXEMPT)


def confusion_grid(metrics: SubsetMetrics) -> list[list[int]]:
    """4×4 混淆矩阵（行=期望，列=实际）；「无判定行」单列在矩阵之外。"""
    grid = []
    for expected in CONFUSION_LABELS:
        row_cells = []
        for actual in CONFUSION_LABELS:
            row_cells.append(metrics.confusion.get((expected, actual), 0))
        grid.append(row_cells)
    return grid


# ---------------------------------------------------------------------------
# 门槛断言（任务 9 步骤 3 / 任务 34 步骤 1 同一口径函数）
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class ThresholdCheck:
    """门槛检查结果：逐项达标 + 最差 10 条误判。"""

    precision: Optional[float]
    recall: Optional[float]
    reject_rate: Optional[float]
    precision_ok: bool
    recall_ok: bool
    reject_rate_ok: bool
    passed: bool
    #: 参与「最差 10 条」排序的全部差异用例（误判 + 证据/依据差异）。
    worst_misjudges: tuple[CaseMatch, ...] = ()

    def severity(self, match: CaseMatch) -> int:
        """误判严重度排序权重：方向性误判 > 该判而拒判 > 豁免不一致 > 其他差异。"""
        if match.actual_verdict in (VERDICT_PASS, VERDICT_FAIL) and match.expected_verdict in (VERDICT_PASS, VERDICT_FAIL):
            return 0  # 方向性误判（达标↔不达标）
        if match.actual_verdict == VERDICT_PENDING and match.expected_verdict != VERDICT_PENDING:
            return 1  # 该判而拒判
        if VERDICT_EXEMPT in (match.expected_verdict, match.actual_verdict or ""):
            return 2
        return 3

    def describe_worst(self, limit: int = 10) -> str:
        """打印最差 ``limit`` 条误判（case_id + 期望 + 实际 + 条款 + 算子参数/decision_path）。"""
        ranked = sorted(self.worst_misjudges, key=lambda m: (self.severity(m), m.case_id))[:limit]
        lines: list[str] = []
        for index, match in enumerate(ranked, start=1):
            params = {k: v for k, v in match.operator_params.items() if k in ("缺项", "观察次数", "阈值", "group", "拒判原因")}
            lines.append(
                f"{index}. {match.case_id}（{match.clause_code}）期望={match.expected_verdict} "
                f"实际={match.actual_verdict or '无判定行'} reason={match.reason_code or '—'} "
                f"decision_path={'→'.join(match.decision_path) or '—'} params={params}"
            )
        return "\n".join(lines) if lines else "（无误判）"


def check_thresholds(matches: Sequence[CaseMatch], metrics: SubsetMetrics) -> ThresholdCheck:
    """门槛断言：precision ≥ 0.90、recall ≥ 0.85、拒判率（门槛口径）≤ 15%。

    不达标即 :attr:`ThresholdCheck.passed` 为 False —— 调用方（测试）据此失败
    并打印最差 10 条误判（:meth:`ThresholdCheck.describe_worst`）。**不得调口径凑数**：
    口径写死在本模块 docstring 与 ``reports/gold-matrix.md``「对拍口径」一节。
    """
    precision_ok = metrics.precision is None or metrics.precision >= PRECISION_MIN
    recall_ok = metrics.recall is None or metrics.recall >= RECALL_MIN
    reject_ok = metrics.reject_rate is None or metrics.reject_rate <= REJECT_RATE_MAX
    worst = tuple(m for m in matches if m.is_misjudge or not m.evidence_ok or m.basis_ok is False)
    return ThresholdCheck(
        precision=metrics.precision,
        recall=metrics.recall,
        reject_rate=metrics.reject_rate,
        precision_ok=precision_ok,
        recall_ok=recall_ok,
        reject_rate_ok=reject_ok,
        passed=precision_ok and recall_ok and reject_ok,
        worst_misjudges=worst,
    )


# ---------------------------------------------------------------------------
# 对拍运行
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class MatrixReport:
    """一次完整对拍的产物（确定性子集 + 语义子集 + 规则集版本）。"""

    deterministic: list[CaseMatch]
    semantic: list[CaseMatch]
    det_metrics: SubsetMetrics
    sem_metrics: SubsetMetrics
    clause_metrics: dict[str, SubsetMetrics]
    rule_set_version: str
    gold_case_total: int
    check: ThresholdCheck

    def worst_misjudges_text(self, limit: int = 10) -> str:
        return self.check.describe_worst(limit)


def run_matrix(
    gold_dir: Optional[str | pathlib.Path] = None,
    *,
    cases: Optional[Sequence[GoldCase]] = None,
    catalog: Any = None,
    semantic_judge: Any = None,
) -> MatrixReport:
    """对拍主入口：加载金标准 → 逐例 ``run_case`` → 比对 → 指标 → 门槛。

    ``cases`` 可注入已加载用例（测试构造场景用；注入时跳过路径白名单 ——
    白名单只约束**目录加载**路径）。``catalog`` / ``semantic_judge`` 透传给
    ``run_case``（修订闭环用覆盖目录重跑；语义判定器缺省不注入 = 降级口径）。
    """
    if cases is None:
        cases = load_matrix_cases(gold_dir)
    cases = list(cases)
    det_cases, sem_cases = split_subsets(cases)

    det_matches: list[CaseMatch] = []
    sem_matches: list[CaseMatch] = []
    rule_set_version = ""
    for case in det_cases + sem_cases:
        result = run_case(case.input, catalog=catalog, semantic_judge=semantic_judge)
        rule_set_version = result.rule_set_version or rule_set_version
        match = match_case(case, result)
        (det_matches if case.clause_code in DETERMINISTIC_CLAUSE_CODES else sem_matches).append(match)

    det_metrics = compute_metrics("确定性子集（CS-R01–R13）", det_matches)
    sem_metrics = compute_metrics("语义子集（CS-R14，单独列出）", sem_matches)
    clause_metrics: dict[str, SubsetMetrics] = {}
    for code in DETERMINISTIC_CLAUSE_CODES:
        subset = [m for m in det_matches if m.clause_code == code]
        if subset:
            clause_metrics[code] = compute_metrics(code, subset)
    check = check_thresholds(det_matches, det_metrics)

    return MatrixReport(
        deterministic=det_matches,
        semantic=sem_matches,
        det_metrics=det_metrics,
        sem_metrics=sem_metrics,
        clause_metrics=clause_metrics,
        rule_set_version=rule_set_version,
        gold_case_total=len(cases),
        check=check,
    )


# ---------------------------------------------------------------------------
# 报告渲染（reports/gold-matrix.md + reports/gold-matrix.csv）
# ---------------------------------------------------------------------------


def _fmt_rate(value: Optional[float]) -> str:
    return f"{value:.4f}" if value is not None else "n/a"


def _fmt_pct(value: Optional[float]) -> str:
    return f"{value:.2%}" if value is not None else "n/a"


def render_markdown(report: MatrixReport, basis_note: Optional[str] = None) -> str:
    """渲染 Markdown 报告：口径 + 三数 + 混淆矩阵 + 分条款 + 误判清单 + R14 + 依据留痕。"""
    det = report.det_metrics
    lines: list[str] = []
    lines.append("# 金标准对拍混淆矩阵报告（M-D · 任务 9 / 33 / 34）")
    lines.append("")
    lines.append("> 由 ``src/core_system_check/gold/matrix.py`` 生成；口径写死，任务 34 的")
    lines.append("> 门槛断言消费同一口径函数 :func:`check_thresholds`。")
    lines.append("")
    lines.append("## 对拍口径（写死）")
    lines.append("")
    lines.append(f"- 用例来源：`tests/gold/cases/*.json`（共 {report.gold_case_total} 例，加载器带路径白名单，")
    lines.append("  压力集 `tests/stress/` 与规模集 `tests/scale/` 物理分开、不进本报告）。")
    lines.append(f"- **确定性子集** = clause_code ∈ CS-R01…CS-R13，共 {det.case_count} 例；")
    lines.append(f"- **语义子集** = CS-R14，共 {report.sem_metrics.case_count} 例，**单独列出、不进确定性子集门槛计算**：")
    lines.append("  未注入语义判定器时 CS-R14 按 E_SEMANTIC_UNAVAILABLE 诚实降级为全待人工；")
    lines.append("  语义通道的协议替身回放另见 `reports/semantic-replay.md`（小样本，不与本报告混算）。")
    lines.append("- 运行入口：`engine.pipeline.run_case(case.input)`，不注入语义判定器，日历按输入年度自动装载离线快照。")
    lines.append("- 匹配规则：拒判行（clause_code=\"\"）按 subject_id / evidence 的 record_id（或 operation_no）")
    lines.append("  匹配判定对象；非拒判行先按用例条款过滤再按判定对象覆盖匹配；decision_path 止于拒判节点可核对拒判位置。")
    lines.append("- precision = TP /（实际确定结论用例数）；recall = TP /（期望确定结论用例数）；")
    lines.append("  TP = 期望与实际一致且均 ∈ {达标, 不达标}。")
    lines.append("- **拒判率（门槛口径）** =（实际=待人工 且 期望≠待人工）/ 确定性子集总用例数 —— 只计「该判而拒判」；")
    lines.append("  负样本「应判不出 / 应拒绝」类的待人工是**正确拒判**（显式拒判优于误判），不计入分子、不进误判清单。")
    lines.append("- **待人工率（原始描述口径）** = 全部实际=待人工 / 总用例数 —— 金标准夹具刻意 ≥50% 负样本，")
    lines.append("  该数反映夹具构成而非内核缺陷，仅如实披露、不作门槛。")
    lines.append(f"- 门槛（spec.md §6 写死）：precision ≥ {PRECISION_MIN}、recall ≥ {RECALL_MIN}、拒判率 ≤ {REJECT_RATE_MAX}。")
    lines.append("")
    lines.append("## 整体三数（确定性子集）")
    lines.append("")
    lines.append("| 指标 | 数值 | 门槛 | 判定 |")
    lines.append("|---|---|---|---|")
    lines.append(
        f"| precision | {_fmt_rate(det.precision)} | ≥ {PRECISION_MIN} | {'达标' if report.check.precision_ok else '**不达标**'} |"
    )
    lines.append(
        f"| recall | {_fmt_rate(det.recall)} | ≥ {RECALL_MIN} | {'达标' if report.check.recall_ok else '**不达标**'} |"
    )
    lines.append(
        f"| 拒判率（门槛口径） | {_fmt_rate(det.reject_rate)} | ≤ {REJECT_RATE_MAX} | {'达标' if report.check.reject_rate_ok else '**不达标**'} |"
    )
    lines.append(f"| 待人工率（原始描述） | {_fmt_rate(det.pending_rate_raw)} | —（披露） | 正确拒判 {det.correct_refusals} 例 |")
    lines.append("")
    lines.append(f"**门槛结论：{'全部达标，判定内核可进入批量运行' if report.check.passed else '存在不达标项，判定内核不得进入批量运行'}。**")
    lines.append("")
    lines.append(f"规则集版本：`{report.rule_set_version}`")
    lines.append("")
    lines.append("## 混淆矩阵（期望 × 实际，确定性子集）")
    lines.append("")
    lines.append("| 期望 \\ 实际 | 达标 | 不达标 | 待人工 | 本期豁免 | 无判定行 |")
    lines.append("|---|---|---|---|---|---|")
    grid = confusion_grid(det)
    none_col = {k: v for k, v in det.confusion.items() if k[1] == "无判定行"}
    for label, row_cells in zip(CONFUSION_LABELS, grid):
        cells = " | ".join(str(cell) for cell in row_cells)
        lines.append(f"| {label} | {cells} | {none_col.get((label, '无判定行'), 0)} |")
    lines.append("")
    lines.append("## 分条款指标（确定性子集）")
    lines.append("")
    lines.append("| 条款 | 用例数 | TP | FP | FN | precision | recall | 拒判率(门槛) | 待人工率(原始) | 门槛 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for code in DETERMINISTIC_CLAUSE_CODES:
        metrics = report.clause_metrics.get(code)
        if metrics is None:
            continue
        clause_check = check_thresholds(
            [m for m in report.deterministic if m.clause_code == code], metrics
        )
        verdict = "达标" if clause_check.passed else "**不达标**"
        lines.append(
            f"| {code} | {metrics.case_count} | {metrics.tp} | {metrics.fp} | {metrics.fn} "
            f"| {_fmt_rate(metrics.precision)} | {_fmt_rate(metrics.recall)} "
            f"| {_fmt_rate(metrics.reject_rate)} | {_fmt_rate(metrics.pending_rate_raw)} | {verdict} |"
        )
    lines.append("")
    lines.append("## 误判清单（确定性子集）")
    lines.append("")
    misjudges = [m for m in report.deterministic if m.is_misjudge]
    if not misjudges:
        lines.append(f"无（{det.case_count} 例全部与人工标注一致）。")
    else:
        lines.append(f"共 {len(misjudges)} 条（按严重度排序，最差 10 条）：")
        lines.append("")
        for line in report.worst_misjudges_text(10).splitlines():
            lines.append(f"- {line}")
    evidence_only = [m for m in report.deterministic if not m.is_misjudge and (not m.evidence_ok or m.basis_ok is False)]
    if evidence_only:
        lines.append("")
        lines.append(f"另有 {len(evidence_only)} 例结论一致但证据/依据存在差异（非门槛项，逐例落盘）：")
        for match in evidence_only:
            lines.append(f"- {match.case_id}：{'；'.join(match.discrepancies)}")
    lines.append("")
    lines.append("## 语义子集（CS-R14，单独列出，不进门槛）")
    lines.append("")
    lines.append("| case_id | 期望 | 实际 | 符合 | 说明 |")
    lines.append("|---|---|---|---|---|")
    for match in report.semantic:
        note = ""
        if match.is_misjudge:
            note = "未注入语义判定器 → E_SEMANTIC_UNAVAILABLE 诚实降级（非内核误判）"
        else:
            note = "降级口径下待人工与期望一致（正确拒判）"
        lines.append(
            f"| {match.case_id} | {match.expected_verdict} | {match.actual_verdict or '无判定行'} "
            f"| {'是' if not match.is_misjudge else '否'} | {note} |"
        )
    lines.append("")
    sem_mismatch = [m for m in report.semantic if m.is_misjudge]
    lines.append(
        f"语义子集 {report.sem_metrics.case_count} 例中 {report.sem_metrics.case_count - len(sem_mismatch)} 例符合、"
        f"{len(sem_mismatch)} 例不符合（降级所致）。全量 89 例口径：确定性子集 {det.case_count - det.misjudges} 例符合 + "
        f"语义子集 {report.sem_metrics.case_count - len(sem_mismatch)} 例符合。"
    )
    lines.append("")
    lines.append("## 依据留痕（口径素材）")
    lines.append("")
    lines.append(basis_note or _default_basis_note())
    lines.append("")
    return "\n".join(lines)


def _default_basis_note() -> str:
    return "\n".join(
        [
            "- 依据文件：`src/core_system_check/clauses/basis/core_systems_18.txt`（《医疗质量安全核心制度要点》18 项全文本地副本）。",
            "- 依据文号：国卫医发〔2018〕8号。",
            "- 涉及条款：二、三级查房制度（二）4（CS-R01–R05）；三、会诊制度（二）2（CS-R06/R07）；",
            "  六、疑难病例讨论制度（二）4（CS-R08）；七、急危重患者抢救制度（二）4（CS-R09/R13）；",
            "  八、术前讨论制度（二）1 /（二）4（CS-R10/R11）；十四、危急值报告制度（二）6（CS-R12）；",
            "  二、三级查房制度（一）定义 / 三、会诊制度（一）定义（CS-R14，语义子集）。",
            "- 夹具留痕：`tests/gold/cases/` 8 个会话文件（S1–S8）共 89 例，annotation_source 恒为 manual_review，",
            "  每例依据经 `gold/schema.py` 的 BasisIndex 回指校验（文号 / 条款号 / 原文摘录）。",
        ]
    )


def render_csv(report: MatrixReport) -> str:
    """渲染 CSV：整体 + 分条款 + 语义子集各一行（机器可读，供回归对比）。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "scope", "clause_code", "case_count", "tp", "fp", "fn",
            "precision", "recall", "reject_rate_gate", "pending_rate_raw",
            "correct_refusals", "misjudges", "thresholds_pass", "rule_set_version",
        ]
    )
    det = report.det_metrics
    writer.writerow(
        [
            "确定性子集整体", "CS-R01..R13", det.case_count, det.tp, det.fp, det.fn,
            _fmt_rate(det.precision), _fmt_rate(det.recall), _fmt_rate(det.reject_rate),
            _fmt_rate(det.pending_rate_raw), det.correct_refusals, det.misjudges,
            int(report.check.passed), report.rule_set_version,
        ]
    )
    for code in DETERMINISTIC_CLAUSE_CODES:
        metrics = report.clause_metrics.get(code)
        if metrics is None:
            continue
        clause_check = check_thresholds([m for m in report.deterministic if m.clause_code == code], metrics)
        writer.writerow(
            [
                "分条款", code, metrics.case_count, metrics.tp, metrics.fp, metrics.fn,
                _fmt_rate(metrics.precision), _fmt_rate(metrics.recall), _fmt_rate(metrics.reject_rate),
                _fmt_rate(metrics.pending_rate_raw), metrics.correct_refusals, metrics.misjudges,
                int(clause_check.passed), report.rule_set_version,
            ]
        )
    sem = report.sem_metrics
    writer.writerow(
        [
            "语义子集（不进门槛）", SEMANTIC_CLAUSE_CODE, sem.case_count, sem.tp, sem.fp, sem.fn,
            _fmt_rate(sem.precision), _fmt_rate(sem.recall), _fmt_rate(sem.reject_rate),
            _fmt_rate(sem.pending_rate_raw), sem.correct_refusals, sem.misjudges,
            "", report.rule_set_version,
        ]
    )
    return buffer.getvalue()


def write_reports(report: MatrixReport, reports_dir: Optional[str | pathlib.Path] = None) -> tuple[pathlib.Path, pathlib.Path]:
    """落盘 ``reports/gold-matrix.md`` 与 ``reports/gold-matrix.csv``，返回路径。"""
    target_dir = pathlib.Path(reports_dir) if reports_dir else DEFAULT_REPORTS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    md_path = target_dir / "gold-matrix.md"
    csv_path = target_dir / "gold-matrix.csv"
    md_path.write_text(render_markdown(report), encoding="utf-8")
    csv_path.write_text(render_csv(report), encoding="utf-8", newline="")
    return md_path, csv_path


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行入口：对拍 89 例 → 落盘报告 → 打印三数与门槛结论。"""
    report = run_matrix()
    md_path, csv_path = write_reports(report)
    det = report.det_metrics
    print(f"金标准对拍完成：{report.gold_case_total} 例（确定性子集 {det.case_count} 例 + 语义子集 {report.sem_metrics.case_count} 例）")
    print(f"precision={_fmt_rate(det.precision)}（≥{PRECISION_MIN}）  recall={_fmt_rate(det.recall)}（≥{RECALL_MIN}）  拒判率={_fmt_rate(det.reject_rate)}（≤{REJECT_RATE_MAX}）")
    print(f"待人工率（原始描述）={_fmt_rate(det.pending_rate_raw)}，正确拒判 {det.correct_refusals} 例")
    print(f"门槛结论：{'达标' if report.check.passed else '不达标'}")
    if not report.check.passed:
        print("最差 10 条误判：")
        print(report.worst_misjudges_text(10))
    print(f"报告：{md_path}")
    print(f"CSV：{csv_path}")
    return 0 if report.check.passed else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())