"""金标准对拍运行器的测试（任务 9 · M-D）。

覆盖四件事 + 一次真跑：

1. **加载器**：路径白名单（只从 tests/gold/ 读；压力集 / 规模集 / 外部路径拒绝）、
   用例号前缀断言（GOLD-）；
2. **比对**：拒判行按 subject_id / record_id 匹配判定对象（decision_path 止于
   拒判节点可核对拒判位置）；条款行按条款 + 判定对象覆盖匹配；排班证据匹配；
   依据 / 证据差异逐例落盘；
3. **报告生成**：markdown / csv 结构完整（三数 + 4×4 混淆矩阵 + 分条款 +
   误判清单 + R14 单独列出 + 依据留痕）；
4. **门槛函数**：check_thresholds 达标 / 不达标两态；不达标时最差 10 条误判可打印；
5. **真跑**：89 例确定性子集三数如实断言（precision ≥ 0.90、recall ≥ 0.85、
   拒判率 ≤ 15%），并把真实三数写进 reports/gold-matrix.*（不达标即测试失败，
   不调口径凑数）。
"""

from __future__ import annotations

import pathlib

import pytest

from core_system_check.engine.pipeline import PipelineResult, run_case
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    EvidenceRef,
    VerdictRow,
)
from core_system_check.gold import matrix as matrix_mod
from core_system_check.gold.matrix import (
    PRECISION_MIN,
    RECALL_MIN,
    REJECT_RATE_MAX,
    CaseMatch,
    GoldMatrixError,
    check_thresholds,
    compute_metrics,
    confusion_grid,
    load_matrix_cases,
    match_case,
    render_csv,
    render_markdown,
    run_matrix,
    split_subsets,
    write_reports,
)
from core_system_check.gold.schema import GoldEvidence

ROOT = pathlib.Path(__file__).resolve().parent.parent
GOLD_DIR = ROOT / "tests" / "gold"
STRESS_DIR = ROOT / "tests" / "stress"
SCALE_DIR = ROOT / "tests" / "scale"


def _row(clause_code: str, verdict: str, *, subject_id: str = "", reason_code: str = "",
         evidence: tuple = (), decision_path: tuple = ("解析", "实体绑定", "规则"),
         basis_no: str = "国卫医发〔2018〕8号", basis_clause: str = "二、三级查房制度（二）4",
         observed_count=None, threshold=None, operator_params=None) -> VerdictRow:
    return VerdictRow(
        clause_code=clause_code,
        basis_doc="domain/corpus/records/core_systems_18_医疗质量安全核心制度要点18项全文.html",
        basis_no=basis_no,
        basis_clause=basis_clause,
        basis_text="",
        ward_code="WARD01",
        staff_id="",
        staff_name="",
        day=None,
        is_workday=None,
        verdict=verdict,
        reason_code=reason_code,
        observed_count=observed_count,
        threshold=threshold,
        fixability="manual",
        rule_set_version="v1-test",
        source_file="case_input",
        evidence=evidence,
        operator_params=operator_params or {},
        decision_path=decision_path,
        subject_id=subject_id,
        subject_type="record" if subject_id and "/" not in subject_id else "group",
    )


def _case(case_id: str, clause_code: str, expected: str, record_ids: tuple = (),
          roster_evidence: bool = False, negative: bool = False, negative_kind: str = "",
          operations: tuple = ()) -> "matrix_mod.GoldCase":
    from core_system_check.gold.schema import GoldCase

    return GoldCase(
        case_id=case_id,
        clause_code=clause_code,
        is_negative=negative,
        negative_kind=negative_kind,
        expected_verdict=expected,
        expected_basis={
            "basis_doc": "domain/corpus/records/core_systems_18_医疗质量安全核心制度要点18项全文.html",
            "basis_no": "国卫医发〔2018〕8号",
            "basis_clause": "二、三级查房制度（二）4",
            "quote": "工作日每天至少查房2次",
        },
        expected_evidence=GoldEvidence(
            must_include_record_ids=record_ids,
            must_include_text=(),
            expect_roster_evidence=roster_evidence,
        ),
        input={
            "ward_code": "WARD01",
            "period": "2026-03",
            "records": [
                {"record_id": rid, "inpatient_no": "脱敏样例-0001", "ward_code": "WARD01",
                 "record_type": "查房", "occurred_at": "2026-03-02 08:30", "staff_id": "10023",
                 "staff_name": "张伟", "staff_title": "主任医师", "text": "查房：评估患者。"}
                for rid in record_ids
            ],
            "duty_slots": [],
            "operations": list(operations),
        },
        annotation_source="manual_review",
        annotator_role="临床科室质控员",
        annotated_at="2026-03-09",
        annotator_note="测试构造用例：仅用于匹配逻辑断言，不进金标准目录。",
    )


# ---------------------------------------------------------------------------
# 1. 加载器：路径白名单
# ---------------------------------------------------------------------------


def test_loader_reads_only_gold_directory():
    """门槛用例集合只从 tests/gold/ 读（89 例全量加载成功）。"""
    cases = load_matrix_cases(GOLD_DIR)
    assert len(cases) == 89
    assert all(case.case_id.startswith("GOLD-") for case in cases)
    assert all(case.annotation_source == "manual_review" for case in cases)


def test_loader_rejects_stress_and_scale_paths():
    """压力集 / 规模集路径被白名单直接拒绝（物理隔离在加载器层 enforced）。"""
    for bad_dir in (STRESS_DIR, SCALE_DIR):
        if bad_dir.exists():
            with pytest.raises(GoldMatrixError):
                load_matrix_cases(bad_dir)
    # 任意非金标准路径同样拒绝
    with pytest.raises(GoldMatrixError):
        load_matrix_cases(ROOT / "tests" / "samples")


def test_split_subsets_deterministic_and_semantic():
    """确定性子集 = CS-R01–R13（83 例）；语义子集 = CS-R14（6 例，单独列出）。"""
    cases = load_matrix_cases(GOLD_DIR)
    det, sem = split_subsets(cases)
    assert len(det) == 83
    assert len(sem) == 6
    assert all(case.clause_code in matrix_mod.DETERMINISTIC_CLAUSE_CODES for case in det)
    assert all(case.clause_code == "CS-R14" for case in sem)


# ---------------------------------------------------------------------------
# 2. 比对：拒判行 / 条款行 / 排班证据匹配
# ---------------------------------------------------------------------------


def test_reject_row_matched_by_subject_id():
    """拒判行（clause_code=""）按 subject_id / record_id 匹配判定对象。"""
    case = _case("GOLD-T-001", "CS-R01", VERDICT_PENDING, record_ids=("GOLD-T-R-001",), negative=True, negative_kind="应拒绝")
    result = PipelineResult(
        verdict_rows=[
            # 同批还有一条别的组的判定行（噪声），不得被误选
            _row("CS-R01", VERDICT_FAIL, subject_id="WARD01/10099/2026-03-02", reason_code="E_BELOW_THRESHOLD"),
            # 拒判行：subject_id = 被拒记录编号，decision_path 止于解析节点
            _row("", VERDICT_PENDING, subject_id="GOLD-T-R-001", reason_code="E_RECORD_UNATTRIBUTABLE",
                 decision_path=("解析",), evidence=(EvidenceRef("case_input", 1, "缺病区编码", "GOLD-T-R-001"),)),
        ]
    )
    match = match_case(case, result)
    assert match.matched is True
    assert match.match_tier == "reject"
    assert match.actual_verdict == VERDICT_PENDING
    assert match.decision_path == ("解析",)  # 拒判位置可核对：止于解析节点
    assert match.reason_code == "E_RECORD_UNATTRIBUTABLE"


def test_clause_row_preferred_when_it_covers_subject():
    """条款行覆盖判定对象时优先于拒判行（先按条款过滤再按覆盖匹配）。"""
    case = _case("GOLD-T-002", "CS-R01", VERDICT_FAIL, record_ids=("GOLD-T-R-002",))
    result = PipelineResult(
        verdict_rows=[
            _row("CS-R01", VERDICT_FAIL, subject_id="WARD01/10023/2026-03-02", reason_code="E_BELOW_THRESHOLD",
                 evidence=(EvidenceRef("case_input", 1, "查房：评估患者。", "GOLD-T-R-002"),),
                 observed_count=1, threshold=2),
            _row("", VERDICT_PENDING, subject_id="OTHER-REC", reason_code="E_RECORD_UNATTRIBUTABLE",
                 decision_path=("解析",)),
        ]
    )
    match = match_case(case, result)
    assert match.matched is True
    assert match.match_tier == "clause"
    assert match.actual_verdict == VERDICT_FAIL
    assert match.observed_count == 1 and match.threshold == 2


def test_roster_evidence_matching():
    """期望排班行证据（0 次查房）→ 匹配携带排班证据的判定行。"""
    case = _case("GOLD-T-003", "CS-R01", VERDICT_FAIL, record_ids=(), roster_evidence=True)
    result = PipelineResult(
        verdict_rows=[
            _row("CS-R01", VERDICT_FAIL, subject_id="WARD01/10023/2026-03-02", reason_code="E_BELOW_THRESHOLD",
                 evidence=(EvidenceRef("case_input", 3, "排班：张伟（10023）2026-03-02 白班，当日无查房记录", ""),),
                 observed_count=0, threshold=2),
        ]
    )
    match = match_case(case, result)
    assert match.matched is True
    assert match.evidence_ok is True


def test_no_covering_row_is_recorded_as_misjudge():
    """无覆盖行 → 误判落盘（actual=None，discrepancies 可回指 case_id）。"""
    case = _case("GOLD-T-004", "CS-R01", VERDICT_PASS, record_ids=("GOLD-T-R-004",))
    result = PipelineResult(verdict_rows=[_row("CS-R02", VERDICT_PASS, subject_id="WARD01/10024/2026-03-02")])
    match = match_case(case, result)
    assert match.is_misjudge is True
    assert match.actual_verdict is None
    assert any("无覆盖行" in item for item in match.discrepancies)


def test_operation_subject_bridge():
    """手术级判定行经 operation_no 桥接：期望证据指向手术记录也能匹配。"""
    import dataclasses

    case = _case("GOLD-T-005", "CS-R10", VERDICT_EXEMPT, record_ids=("GOLD-T-R-005",),
                 operations=({"operation_no": "OP-T-001", "staff_id": "10023",
                              "started_at": "2026-03-02 08:00", "ended_at": "2026-03-02 09:30",
                              "is_emergency": True},))
    # 给期望记录补 operation_no 字段（桥接键）
    case.input["records"][0]["operation_no"] = "OP-T-001"
    op_row = _row("CS-R10", VERDICT_EXEMPT, subject_id="OP-T-001",
                  evidence=(EvidenceRef("case_input", 1, "手术：OP-T-001 急诊", "OP-T-001"),))
    op_row = dataclasses.replace(op_row, subject_type="operation")
    result = PipelineResult(verdict_rows=[op_row])
    match = match_case(case, result)
    assert match.matched is True
    assert match.actual_verdict == VERDICT_EXEMPT


# ---------------------------------------------------------------------------
# 3. 指标与门槛函数
# ---------------------------------------------------------------------------


def _match(case_id: str, expected: str, actual, clause: str = "CS-R01", **kwargs) -> CaseMatch:
    return CaseMatch(
        case_id=case_id,
        clause_code=clause,
        session_id="T",
        is_negative=kwargs.pop("is_negative", False),
        negative_kind=kwargs.pop("negative_kind", ""),
        expected_verdict=expected,
        actual_verdict=actual,
        matched=expected == actual,
        match_tier=kwargs.pop("match_tier", "clause"),
        reason_code=kwargs.pop("reason_code", ""),
        decision_path=kwargs.pop("decision_path", ("解析", "实体绑定", "规则")),
        observed_count=kwargs.pop("observed_count", None),
        threshold=kwargs.pop("threshold", None),
        operator_params=kwargs.pop("operator_params", {}),
        **kwargs,
    )


def test_metrics_and_thresholds_pass_on_clean_set():
    """全对 → precision=recall=1.0、拒判率（门槛口径）=0、正确拒判不计误判。"""
    matches = [
        _match("GOLD-T-101", VERDICT_PASS, VERDICT_PASS),
        _match("GOLD-T-102", VERDICT_FAIL, VERDICT_FAIL),
        _match("GOLD-T-103", VERDICT_PENDING, VERDICT_PENDING, is_negative=True, negative_kind="应判不出"),
        _match("GOLD-T-104", VERDICT_EXEMPT, VERDICT_EXEMPT, is_negative=True, negative_kind="应判不出"),
    ]
    metrics = compute_metrics("测试", matches)
    check = check_thresholds(matches, metrics)
    assert metrics.precision == 1.0 and metrics.recall == 1.0
    assert metrics.reject_rate == 0.0
    assert metrics.pending_rate_raw == 0.25  # 原始口径如实披露
    assert metrics.correct_refusals == 1
    assert check.passed is True


def test_metrics_fail_on_wrong_direction():
    """达标↔不达标反向 → precision/recall 下降、误判入清单。"""
    matches = [
        _match("GOLD-T-201", VERDICT_PASS, VERDICT_PASS),
        _match("GOLD-T-202", VERDICT_PASS, VERDICT_FAIL),  # 方向性误判
        _match("GOLD-T-203", VERDICT_FAIL, VERDICT_PASS),  # 方向性误判
    ]
    metrics = compute_metrics("测试", matches)
    check = check_thresholds(matches, metrics)
    # precision = 1/3 < 0.90，recall = 1/3 < 0.85
    assert metrics.precision < PRECISION_MIN
    assert metrics.recall < RECALL_MIN
    assert check.passed is False
    assert check.precision_ok is False and check.recall_ok is False
    assert len(check.worst_misjudges) == 2


def test_worst_ten_printed_on_failure():
    """不达标时打印最差 10 条误判（构造 12 条，截断到 10）。"""
    matches = []
    for i in range(12):
        matches.append(_match(f"GOLD-T-3{i:02d}", VERDICT_PASS, VERDICT_FAIL))
    metrics = compute_metrics("测试", matches)
    check = check_thresholds(matches, metrics)
    assert check.passed is False
    text = check.describe_worst(10)
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 10
    assert "GOLD-T-3" in text
    assert "期望=达标" in text and "实际=不达标" in text


def test_wrongful_refusal_counts_in_gate_reject_rate():
    """拒判率门槛口径：该判而拒判计入分子；正确拒判（应判不出/应拒绝）不计入。"""
    matches = [
        _match("GOLD-T-401", VERDICT_PASS, VERDICT_PENDING),  # 该判而拒判 → 计入
        _match("GOLD-T-402", VERDICT_PENDING, VERDICT_PENDING, is_negative=True, negative_kind="应拒绝"),  # 正确拒判 → 不计入
        _match("GOLD-T-403", VERDICT_FAIL, VERDICT_FAIL),
    ]
    metrics = compute_metrics("测试", matches)
    # 门槛口径 = 1/3；原始口径 = 2/3
    assert metrics.reject_rate == pytest.approx(1 / 3)
    assert metrics.pending_rate_raw == pytest.approx(2 / 3)
    assert metrics.correct_refusals == 1


def test_confusion_grid_shape():
    """4×4 混淆矩阵：行=期望（达标/不达标/待人工/本期豁免），列=实际同序。"""
    matches = [
        _match("GOLD-T-501", VERDICT_PASS, VERDICT_PASS),
        _match("GOLD-T-502", VERDICT_PASS, VERDICT_FAIL),
        _match("GOLD-T-503", VERDICT_PENDING, VERDICT_PENDING),
    ]
    metrics = compute_metrics("测试", matches)
    grid = confusion_grid(metrics)
    assert len(grid) == 4 and all(len(row) == 4 for row in grid)
    assert grid[0][0] == 1  # 期望达标 → 实际达标
    assert grid[0][1] == 1  # 期望达标 → 实际不达标
    assert grid[2][2] == 1  # 期望待人工 → 实际待人工


# ---------------------------------------------------------------------------
# 4. 报告生成
# ---------------------------------------------------------------------------


def test_render_markdown_and_csv_structure(real_report):
    """报告结构完整：口径 / 三数 / 混淆矩阵 / 分条款 / 误判清单 / R14 / 依据留痕。"""
    report, _, _ = real_report
    md = render_markdown(report)
    csv_text = render_csv(report)
    for fragment in ("对拍口径", "整体三数", "混淆矩阵", "分条款指标", "误判清单",
                     "语义子集", "依据留痕", "国卫医发〔2018〕8号", "precision", "recall", "拒判率"):
        assert fragment in md, f"markdown 报告缺少片段：{fragment}"
    header = csv_text.splitlines()[0]
    assert "precision" in header and "reject_rate_gate" in header and "rule_set_version" in header
    # CSV 含整体行 + 13 个分条款行 + 语义子集行
    rows = csv_text.splitlines()[1:]
    assert len(rows) == 1 + 13 + 1


def test_write_reports_to_custom_dir(tmp_path):
    """报告落盘：markdown + csv 两文件（写入指定目录）。"""
    report = run_matrix(cases=load_matrix_cases(GOLD_DIR)[:12])  # 小切片加速
    md_path, csv_path = write_reports(report, reports_dir=tmp_path)
    assert md_path.exists() and csv_path.exists()
    assert "整体三数" in md_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. 真跑：89 例三数如实断言（不达标即失败，不调口径凑数）
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def real_report():
    """对 89 例真跑一次对拍，并把真实三数写进 reports/gold-matrix.*（任务 9 步骤 5）。"""
    report = run_matrix()
    md_path, csv_path = write_reports(report)
    return report, md_path, csv_path


def test_real_run_subset_sizes(real_report):
    report, _, _ = real_report
    assert report.gold_case_total == 89
    assert report.det_metrics.case_count == 83
    assert report.sem_metrics.case_count == 6


def test_real_run_three_numbers_meet_thresholds(real_report):
    """确定性子集真实三数：precision ≥ 0.90、recall ≥ 0.85、拒判率 ≤ 15%。

    如实报告：若某数不达标，此断言失败并把最差 10 条误判打出来 —— 不得调口径凑数，
    不达标现象与归因线索交任务 33 的归因机制处理。
    """
    report, _, _ = real_report
    det = report.det_metrics
    check = report.check
    assert check.precision_ok, f"precision {det.precision} < {PRECISION_MIN}\n{report.worst_misjudges_text(10)}"
    assert check.recall_ok, f"recall {det.recall} < {RECALL_MIN}\n{report.worst_misjudges_text(10)}"
    assert check.reject_rate_ok, f"拒判率 {det.reject_rate} > {REJECT_RATE_MAX}\n{report.worst_misjudges_text(10)}"
    assert check.passed is True
    # 门槛口径与原始口径都如实落报告
    assert det.correct_refusals == 20  # 应判不出/应拒绝负样本的正确拒判
    assert det.pending_rate_raw == pytest.approx(20 / 83)


def test_real_run_confusion_matrix_diagonal(real_report):
    """真实混淆矩阵：确定性子集全部落在对角线（期望=实际），无误判。"""
    report, _, _ = real_report
    det = report.det_metrics
    assert det.misjudges == 0
    grid = confusion_grid(det)
    off_diagonal = sum(
        cell for row_index, row in enumerate(grid) for col_index, cell in enumerate(row)
        if row_index != col_index
    )
    assert off_diagonal == 0
    # 对角线：达标 35 / 不达标 27 / 待人工 20 / 本期豁免 1
    assert grid[0][0] == 35 and grid[1][1] == 27 and grid[2][2] == 20 and grid[3][3] == 1


def test_real_run_r14_listed_separately(real_report):
    """R14 用例单独列出、不进门槛：6 例中 4 例符合（降级口径下待人工=期望），
    2 例不符合（GOLD-S6-001/S6-002 期望达标，未注入语义判定器诚实降级）。"""
    report, _, _ = real_report
    sem = report.semantic
    assert len(sem) == 6
    mismatched = {m.case_id for m in sem if m.is_misjudge}
    assert mismatched == {"GOLD-S6-001", "GOLD-S6-002"}
    for match in sem:
        if match.case_id in mismatched:
            assert match.expected_verdict == VERDICT_PASS
            assert match.actual_verdict == VERDICT_PENDING
            assert match.reason_code == "E_SEMANTIC_UNAVAILABLE"
    # R14 不进确定性子集门槛：语义子集指标单独计算
    assert report.sem_metrics.case_count == 6


def test_real_report_files_contain_three_numbers(real_report):
    """reports/gold-matrix.* 落盘且含真实三数与 rule_set_version。"""
    report, md_path, csv_path = real_report
    assert md_path.name == "gold-matrix.md" and csv_path.name == "gold-matrix.csv"
    md_text = md_path.read_text(encoding="utf-8")
    # 真实三数原样出现在报告里（如实——不达标时此断言同样失败，不调口径凑数）
    assert _fmt(report.det_metrics.precision) in md_text
    assert _fmt(report.det_metrics.recall) in md_text
    assert _fmt(report.det_metrics.reject_rate) in md_text
    assert report.rule_set_version.startswith("v1-")
    assert report.rule_set_version in md_text
    csv_text = csv_path.read_text(encoding="utf-8")
    assert "确定性子集整体" in csv_text


def _fmt(value):
    return f"{value:.4f}" if value is not None else "n/a"


def test_real_run_is_deterministic(real_report):
    """同输入两次对拍结论逐例一致（可复现）。"""
    report, _, _ = real_report
    again = run_matrix()
    first = [(m.case_id, m.actual_verdict, m.reason_code) for m in report.deterministic]
    second = [(m.case_id, m.actual_verdict, m.reason_code) for m in again.deterministic]
    assert first == second