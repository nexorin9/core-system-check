# -*- coding: utf-8 -*-
"""任务 52 · benchmark：人工基线 vs 本产品的耗时与结论条数比对。

把 spec.md §12 的惊艳点变成可复核的数字：**同一批 40 份脱敏记录**（取自
``tests/gold/cases/`` 的金标准人工标注夹具），人工基线与本产品各跑一遍，
记耗时与结论条数，并核对机器结论与人工基线结论的差异条数与原因。

运行（产品根目录）::

    $env:PYTHONIOENCODING='utf-8'
    $env:PYTHONPATH='src'
    python scripts/benchmark.py

产物（本脚本只新增以下文件，不改动任何既有源码 / 既有报告）：

* ``reports/benchmark.md``         —— 比对报告（七节，口径与诚实声明齐备）；
* ``reports/benchmark-detail.csv`` —— 40 例逐例明细（选取清单 + 比对结果）；
* ``logs/benchmark-run.log``       —— 本次运行的原始计时与计数（证据落盘）；
* ``logs/benchmark_cache.db``      —— 增量缓存比对用 SQLite 状态库（每次运行重建）。

三条纪律（与任务 52 原文一致）：

1. **人工基线不编造**：基线结论 = 金标准人工标注 ``expected_verdict``
   （``annotation_source`` 恒为 ``manual_review``，标注口径见 ``tests/gold/README.md``）；
   基线耗时 = **明示假设**——引用 spec.md §12 / ideas.md「人工翻 200–400 份病程
   （2–3 小时）」换算单份耗时区间，写明是项目立项假设、不是本次实测。
2. **本产品真跑**：逐例 ``engine.pipeline.run_case(case.input)``，**不注入语义判定器**
   ——CS-R14 按降级口径全待人工（与 spec §9 / gold-matrix 语义子集同口径），如实计入
   不可判定，不调口径凑一致。
3. **比对口径与金标准对拍一致**：复用 ``gold.matrix.match_case`` ——拒判行
   （``clause_code=""``）按 ``subject_id`` / 证据 ``record_id`` 匹配判定对象，
   非拒判行先按条款过滤再按判定对象覆盖匹配。

增量缓存（任务 52 步骤 4）：首跑「解析 → 判定 → 落库 → 登记缓存键」，二跑
「重新解析（缓存键依赖记录内容，取数必须先发生）→ 键计算 → 查询命中 → 跳过
判定与落库 → 读回库内结论」，断言二跑 < 首跑 1/5；若计时边界导致比值达不到，
如实报告并给出解析段 / 判定落库段的分解口径。
"""

from __future__ import annotations

import csv
import json
import pathlib
import platform
import sys
import time
from collections import Counter, defaultdict

# ---------------------------------------------------------------------------
# 路径自举：PYTHONPATH=src 之外，直接 ``python scripts/benchmark.py`` 也能跑
# ---------------------------------------------------------------------------
PRODUCT_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = PRODUCT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from core_system_check.engine.gold_bridge import convert_case_input
from core_system_check.engine.pipeline import PipelineResult, run_case
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    VerdictRow,
    compliance_by_clause,
)
from core_system_check.gold.matrix import (
    SEMANTIC_CLAUSE_CODE,
    load_matrix_cases,
    match_case,
)
from core_system_check.gold.schema import GoldCase
from core_system_check.reporting.drafts import RectificationDraft, generate_drafts
from core_system_check.store import (
    STATE_PENDING_JUDGE,
    AuditRepository,
    BatchRepository,
    CacheRepository,
    VerdictRepository,
    compute_cache_key,
    lookup,
    mark_cached,
    open_db,
)
from core_system_check.store.repo import batch_ref_of

REPORTS_DIR = PRODUCT_ROOT / "reports"
LOGS_DIR = PRODUCT_ROOT / "logs"
DB_PATH = LOGS_DIR / "benchmark_cache.db"
MD_PATH = REPORTS_DIR / "benchmark.md"
CSV_PATH = REPORTS_DIR / "benchmark-detail.csv"
LOG_PATH = LOGS_DIR / "benchmark-run.log"

#: 批次规模（任务 52 原文：同一批 40 份脱敏记录）。
BATCH_SIZE = 40

#: 人工基线计时假设的出处（原文引用，报告 §2 / §7 必须带出处）。
MANUAL_TIME_SOURCES = (
    "spec.md §12（第 142 行）：「把『本月核心制度落实情况』的核查从人工翻 "
    "200–400 份病程（2–3 小时）压到 3 分钟内跑完，且每条结论多出『条款号 + 依据条文 + "
    "证据行 + 整改草稿』。—— 须有 benchmark 任务：对同一批 40 份脱敏记录做人工基线 vs "
    "本产品计时与条数比对，结果落盘。」",
    "spec.md §1（第 18 行）：「频率：月频全量批次 ＋ 周频抽查 ＋ 季频院级汇总。省下的"
    "重复步骤：①人工翻 200–400 份病程数次数 …」",
    "ideas.md（第 16 行，friction）：「临床科室质控员 / 科主任；触发时刻 = 每月一次科室"
    "核心制度自查（+ 每周抽查若干项）；一次约 2–3 小时，翻 200–400 份病程记录。」",
    "ideas.md（第 113 行，惊艳点）：「把『本月核心制度落实情况』的核查从人工翻病历 "
    "2–3 小时压到 3 分钟内 …」",
)

#: 单份病程耗时区间（分钟）：2 小时 ÷ 400 份 = 0.30；3 小时 ÷ 200 份 = 0.90。
#: 这是立项假设的换算，不是本次实测——报告必须原样声明。
NOTE_MINUTES_LO = 120.0 / 400.0
NOTE_MINUTES_HI = 180.0 / 200.0


# ---------------------------------------------------------------------------
# 40 例选取规则（确定性、可复现：无随机数）
# ---------------------------------------------------------------------------


def select_batch(cases: list[GoldCase], target: int = BATCH_SIZE) -> list[GoldCase]:
    """按条款分层、层内按 case_id 字典序的轮转抽样（round-robin）。

    规则（写死，重跑一致）：

    1. 全部用例按 ``clause_code`` 分组，组内按 ``case_id`` 字典序排序；
    2. 条款码按字典序轮转：每一轮从每个尚有余量的条款组取 1 例，直到取满
       ``target`` 例——这保证 14 个条款（CS-R01–R14）全部被覆盖、且每条款
       的入选例数尽量均衡（大条款 CS-R01 不会挤占小条款的名额）；
    3. 不使用随机数：选取完全由夹具内容决定，重跑产物一致。

    病区 / 期间覆盖（跨 ≥2 病区、≥2 期间）由夹具构成天然满足（WARD01/52 例、
    WARD02/37 例；2026-01/03/04 三期间），选取后在 :func:`assert_batch_shape`
    里硬断言，不满足即失败、不静默。
    """
    by_clause: dict[str, list[GoldCase]] = defaultdict(list)
    for case in cases:
        by_clause[case.clause_code].append(case)
    for code in by_clause:
        by_clause[code].sort(key=lambda item: item.case_id)
    codes = sorted(by_clause)

    picked: list[GoldCase] = []
    cursor = {code: 0 for code in codes}
    while len(picked) < target:
        progressed = False
        for code in codes:
            if cursor[code] < len(by_clause[code]):
                picked.append(by_clause[code][cursor[code]])
                cursor[code] += 1
                progressed = True
                if len(picked) >= target:
                    break
        if not progressed:
            raise RuntimeError(f"夹具不足 {target} 例（实际可取 {len(picked)} 例）")
    return picked


def assert_batch_shape(batch: list[GoldCase]) -> None:
    """批次构成硬断言：规模 / 跨病区 / 跨期间 / 条款覆盖。"""
    wards = {case.ward_code for case in batch}
    periods = {case.period for case in batch}
    clauses = {case.clause_code for case in batch}
    assert len(batch) == BATCH_SIZE, f"批次规模 {len(batch)} ≠ {BATCH_SIZE}"
    assert {"WARD01", "WARD02"} <= wards, f"病区覆盖不足 2 个：{sorted(wards)}"
    assert len(periods) >= 2, f"期间覆盖不足 2 个：{sorted(periods)}"
    assert len(clauses) == 14, f"条款覆盖 {len(clauses)}/14：{sorted(clauses)}"


# ---------------------------------------------------------------------------
# 判定行一致性比对键（与 tests/test_store_cache.py 的 row_key 同口径：
# dict 键序不影响 ==，threshold / operator_params 规范化后比对）
# ---------------------------------------------------------------------------


def row_key(row: VerdictRow):
    return (
        row.clause_code,
        row.basis_doc,
        row.basis_no,
        row.basis_clause,
        row.basis_text,
        row.ward_code,
        row.staff_id,
        row.staff_name,
        None if row.day is None else row.day.isoformat(),
        row.is_workday,
        row.verdict,
        row.reason_code,
        row.observed_count,
        json.dumps(row.threshold, ensure_ascii=False, sort_keys=True),
        row.fixability,
        row.rule_set_version,
        row.source_file,
        tuple((e.source_file, e.line_no, e.text, e.record_id) for e in row.evidence),
        tuple(sorted(row.operator_params.items())),
        row.decision_path,
        row.denominator_note,
        row.subject_id,
        row.subject_type,
    )


# ---------------------------------------------------------------------------
# 差异原因归纳（逐条列出，不调口径凑一致）
# ---------------------------------------------------------------------------


def diff_reason(case: GoldCase, match) -> str:
    """一条用例的差异原因（人工 expected_verdict vs 机器 actual_verdict）。"""
    parts: list[str] = []
    if match.actual_verdict is None:
        parts.append("未定位到覆盖用例判定对象的判定行（match_tier=none）")
    elif not match.matched:
        parts.append(
            f"结论不一致：人工期望「{match.expected_verdict}」，机器实际「{match.actual_verdict}」"
        )
    if case.clause_code == SEMANTIC_CLAUSE_CODE and match.actual_verdict == VERDICT_PENDING:
        parts.append(
            "CS-R14 语义条款：本次运行未注入语义判定器，按降级口径全待人工"
            "（reason_code=E_SEMANTIC_UNAVAILABLE，降级批、非内核误判；与 gold-matrix "
            "语义子集同口径）"
        )
    if match.reason_code:
        parts.append(f"机器原因码：{match.reason_code}")
    for issue in match.discrepancies:
        if issue not in parts:
            parts.append(issue)
    return "；".join(parts)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def main() -> int:
    started_wall = time.time()

    # -- 0. 夹具加载（gold.matrix 的路径白名单加载器：只读 tests/gold/，全量 schema 校验）
    cases = load_matrix_cases()
    assert len(cases) >= BATCH_SIZE, f"金标准夹具不足 {BATCH_SIZE} 例（实际 {len(cases)}）"
    gold_total = len(cases)
    sessions = sorted({case.session_id for case in cases})

    # -- 1. 选定 40 例（确定性轮转分层抽样）
    batch = select_batch(cases)
    assert_batch_shape(batch)
    batch_ids = [case.case_id for case in batch]

    ward_counts = Counter(case.ward_code for case in batch)
    period_counts = Counter(case.period for case in batch)
    clause_counts = Counter(case.clause_code for case in batch)
    role_counts = Counter(case.annotator_role for case in batch)
    negative_counts = Counter(
        ("负样本:" + case.negative_kind) if case.is_negative else "正样本" for case in batch
    )
    n_records = sum(len(case.records) for case in batch)
    n_slots = sum(len(case.duty_slots) for case in batch)
    n_operations = sum(len(case.operations) for case in batch)

    # -- 2. 人工基线（结论 = 金标准人工标注；耗时 = 明示假设换算区间）
    baseline_expected = Counter(case.expected_verdict for case in batch)
    baseline_minutes_lo = n_records * NOTE_MINUTES_LO
    baseline_minutes_hi = n_records * NOTE_MINUTES_HI

    # -- 3. 本产品首跑：逐例 run_case（不注入语义判定器 → CS-R14 降级口径）
    results: dict[str, PipelineResult] = {}
    matches = {}
    drafts: dict[str, list[RectificationDraft]] = {}
    t_judge_start = time.perf_counter()
    for case in batch:
        result = run_case(case.input)  # 公共入口：金标准 input 形态直喂
        results[case.case_id] = result
        matches[case.case_id] = match_case(case, result)
        drafts[case.case_id] = generate_drafts(result.verdict_rows)
    t_pipeline = time.perf_counter() - t_judge_start

    rule_set_versions = {result.rule_set_version for result in results.values()}
    assert len(rule_set_versions) == 1, f"规则集版本不唯一：{rule_set_versions}"
    rule_set_version = rule_set_versions.pop()

    all_rows: list[VerdictRow] = [
        row for case in batch for row in results[case.case_id].verdict_rows
    ]
    verdict_counts = Counter(row.verdict for row in all_rows)
    pending_rows = [row for row in all_rows if row.verdict == VERDICT_PENDING]
    reject_rows = [row for row in all_rows if row.clause_code == ""]
    semantic_pending_rows = [
        row for row in pending_rows if row.clause_code == SEMANTIC_CLAUSE_CODE
    ]
    evidence_refs = sum(len(row.evidence) for row in all_rows)
    rows_with_evidence = sum(1 for row in all_rows if row.evidence)
    drafts_all = [draft for case in batch for draft in drafts[case.case_id]]
    drafts_non_exempt = [draft for draft in drafts_all if draft.fixability != "exempt"]
    compliance = compliance_by_clause(all_rows)
    degraded_cases = sum(1 for result in results.values() if result.degraded)

    # 用例级比对（与 gold-matrix 同口径：match_case）
    consistent = [case for case in batch if matches[case.case_id].matched]
    inconsistent = [case for case in batch if not matches[case.case_id].matched]
    det_cases = [case for case in batch if case.clause_code != SEMANTIC_CLAUSE_CODE]
    sem_cases = [case for case in batch if case.clause_code == SEMANTIC_CLAUSE_CODE]
    det_consistent = [case for case in det_cases if matches[case.case_id].matched]
    sem_consistent = [case for case in sem_cases if matches[case.case_id].matched]
    evidence_only_issues = [
        case
        for case in consistent
        if matches[case.case_id].evidence_issues
    ]
    consistent_case_verdicts = Counter(
        matches[case.case_id].expected_verdict for case in consistent
    )

    # -- 4. 首跑落库段（批次 / 判定行 / 逐行审计 / 缓存键登记；与 store 的
    #        批次级事务口径一致：同 (病区, 期间, 规则集) 一个批次，整批替换落库）
    groups: dict[tuple[str, str], list[GoldCase]] = defaultdict(list)
    for case in batch:
        groups[(case.ward_code, case.period)].append(case)

    for suffix in ("", "-wal", "-shm"):  # 每次运行重建状态库 → 首跑必为冷缓存
        stale = pathlib.Path(str(DB_PATH) + suffix)
        if stale.exists():
            stale.unlink()
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    conn = open_db(DB_PATH)
    batch_repo = BatchRepository(conn)
    verdict_repo = VerdictRepository(conn)
    audit_repo = AuditRepository(conn)
    cache_repo = CacheRepository(conn)

    t_persist_start = time.perf_counter()
    batch_refs: dict[tuple[str, str], str] = {}
    cold_rows_by_group: dict[tuple[str, str], list[VerdictRow]] = {}
    with conn:  # 批次级原子性：判定行 + 逐行审计 + 缓存键同事务
        for (ward, period), group_cases in sorted(groups.items()):
            record = batch_repo.get_or_create(
                ward, period, rule_set_version, state=STATE_PENDING_JUDGE
            )
            batch_refs[(ward, period)] = record.batch_ref
            rows = [
                row
                for case in group_cases
                for row in results[case.case_id].verdict_rows
            ]
            cold_rows_by_group[(ward, period)] = rows
            verdict_repo.replace_for_batch(record.batch_ref, rows)
            for row in rows:
                audit_repo.append(
                    "verdict_row_persisted",
                    {
                        "clause_code": row.clause_code,
                        "ward_code": row.ward_code,
                        "staff_id": row.staff_id,
                        "day": row.day.isoformat() if row.day else "",
                        "verdict": row.verdict,
                        "rule_set_version": row.rule_set_version,
                    },
                    batch_ref=record.batch_ref,
                    actor="benchmark",
                )
            for case in group_cases:
                conversion = results[case.case_id].case_conversion
                mark_cached(
                    cache_repo,
                    record.batch_ref,
                    ward,
                    period,
                    conversion.records,
                    rule_set_version,
                )
    t_persist = time.perf_counter() - t_persist_start
    t_cold_total = t_pipeline + t_persist

    # -- 5. 纯解析成本（计时边界：缓存键依赖记录内容，取数解析必须先发生；
    #        两跑都含解析段，单列出来供 §6 解释比值口径）
    t_parse_start = time.perf_counter()
    for case in batch:
        convert_case_input(case.input)
    t_parse = time.perf_counter() - t_parse_start

    # -- 6. 二跑（热）：重新解析 → 键计算 → 查询命中 → 跳过判定与落库 →
    #        读回库内结论（命中路径沿用的就是这些行）
    t_warm_start = time.perf_counter()
    hits = 0
    for case in batch:
        conversion = convert_case_input(case.input)  # 解析必须先发生（键依赖内容）
        key = compute_cache_key(
            conversion.ward_code,
            conversion.period,
            conversion.records,
            rule_set_version,
        )
        if lookup(cache_repo, key) is not None:
            hits += 1
    readback_by_group = {
        group_key: verdict_repo.list_for_batch(batch_ref)
        for group_key, batch_ref in sorted(batch_refs.items())
    }
    t_warm = time.perf_counter() - t_warm_start
    conn.close()

    cache_ratio = t_warm / t_cold_total if t_cold_total else float("inf")
    cache_ratio_ok = cache_ratio < 0.2  # 任务验收：二跑 < 首跑 1/5
    # 结论逐条一致：库内读回行 vs 首跑内存行（多重集相等）
    conclusions_identical = all(
        sorted(map(repr, map(row_key, readback))) == sorted(map(repr, map(row_key, cold_rows)))
        for (readback, cold_rows) in (
            (readback_by_group[key], cold_rows_by_group[key]) for key in sorted(cold_rows_by_group)
        )
    )
    assert hits == BATCH_SIZE, f"二跑缓存命中 {hits}/{BATCH_SIZE}，应全部命中"
    assert conclusions_identical, "二跑读回结论与首跑判定行不一致"

    # 判定落库段落差（store-agent 口径参考：缓存跳过的是「判定 → 落库」整段）
    skipped_segment_cold = t_pipeline + t_persist - t_parse  # 首跑中解析以外的段
    skipped_segment_warm = t_warm - t_parse  # 二跑中解析以外的段（键 + 查询 + 读回）
    skipped_ratio = (
        skipped_segment_warm / skipped_segment_cold if skipped_segment_cold else float("inf")
    )

    # -- 7. 明细 CSV（reports/benchmark-detail.csv：选取清单 + 逐例比对）
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    # newline=""：关闭写路径的换行翻译——否则 Windows 下 csv 的 \r\n 会被
    # 再翻译一次成 \r\r\n（空行假象）。直接写文件对象是 csv 模块的规范用法。
    csv_file = open(CSV_PATH, "w", encoding="utf-8", newline="")
    writer = csv.writer(csv_file)
    writer.writerow(
        [
            "case_id", "ward", "period", "clause", "人工标注expected_verdict",
            "机器verdict", "是否一致", "差异原因",
            "session_id", "is_negative", "negative_kind", "annotator_role",
            "match_tier", "机器reason_code", "判定行数", "证据行条数", "整改草稿条数",
        ]
    )
    for case in batch:
        match = matches[case.case_id]
        result = results[case.case_id]
        reason = diff_reason(case, match)
        if match.matched and match.evidence_issues:
            reason = (
                "结论一致；证据差异（非门槛项，逐例披露）：" + "；".join(match.evidence_issues)
            )
        writer.writerow(
            [
                case.case_id,
                case.ward_code,
                case.period,
                case.clause_code,
                case.expected_verdict,
                match.actual_verdict if match.actual_verdict is not None else "（无覆盖行）",
                "是" if match.matched else "否",
                reason,
                case.session_id,
                "是" if case.is_negative else "否",
                case.negative_kind,
                case.annotator_role,
                match.match_tier,
                match.reason_code,
                len(result.verdict_rows),
                sum(len(row.evidence) for row in result.verdict_rows),
                len(drafts[case.case_id]),
            ]
        )
    csv_file.close()

    # -- 8. 报告 markdown（reports/benchmark.md，七节）
    md = render_markdown(
        batch=batch,
        ward_counts=ward_counts,
        period_counts=period_counts,
        clause_counts=clause_counts,
        role_counts=role_counts,
        negative_counts=negative_counts,
        n_records=n_records,
        n_slots=n_slots,
        n_operations=n_operations,
        baseline_expected=baseline_expected,
        baseline_minutes_lo=baseline_minutes_lo,
        baseline_minutes_hi=baseline_minutes_hi,
        t_pipeline=t_pipeline,
        t_persist=t_persist,
        t_cold_total=t_cold_total,
        t_parse=t_parse,
        t_warm=t_warm,
        cache_ratio=cache_ratio,
        cache_ratio_ok=cache_ratio_ok,
        skipped_segment_cold=skipped_segment_cold,
        skipped_segment_warm=skipped_segment_warm,
        skipped_ratio=skipped_ratio,
        hits=hits,
        conclusions_identical=conclusions_identical,
        rule_set_version=rule_set_version,
        verdict_counts=verdict_counts,
        all_rows=all_rows,
        pending_rows=pending_rows,
        reject_rows=reject_rows,
        semantic_pending_rows=semantic_pending_rows,
        evidence_refs=evidence_refs,
        rows_with_evidence=rows_with_evidence,
        drafts_all=drafts_all,
        drafts_non_exempt=drafts_non_exempt,
        compliance=compliance,
        degraded_cases=degraded_cases,
        consistent=consistent,
        inconsistent=inconsistent,
        det_cases=det_cases,
        sem_cases=sem_cases,
        det_consistent=det_consistent,
        sem_consistent=sem_consistent,
        gold_total=gold_total,
        sessions=sessions,
        evidence_only_issues=evidence_only_issues,
        consistent_case_verdicts=consistent_case_verdicts,
        matches=matches,
        drafts=drafts,
        results=results,
    )
    MD_PATH.write_text(md, encoding="utf-8")

    # -- 9. 原始证据落盘（logs/benchmark-run.log）
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    log_lines = [
        f"# benchmark 运行日志（任务 52）  wall={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(started_wall))}",
        f"python={platform.python_version()} platform={platform.platform()} machine={platform.machine()}",
        f"batch_size={len(batch)} records={n_records} slots={n_slots} operations={n_operations}",
        f"wards={dict(sorted(ward_counts.items()))} periods={dict(sorted(period_counts.items()))}",
        f"clauses={dict(sorted(clause_counts.items()))}",
        f"rule_set_version={rule_set_version}",
        f"t_pipeline={t_pipeline:.6f}s t_persist={t_persist:.6f}s t_cold_total={t_cold_total:.6f}s",
        f"t_parse={t_parse:.6f}s t_warm={t_warm:.6f}s",
        f"cache_ratio={cache_ratio:.6f} (ok<0.2: {cache_ratio_ok})",
        f"skipped_segment: cold={skipped_segment_cold:.6f}s warm={skipped_segment_warm:.6f}s ratio={skipped_ratio:.6f}",
        f"cache_hits={hits}/{BATCH_SIZE} conclusions_identical={conclusions_identical}",
        f"verdict_rows={len(all_rows)} counts={dict(verdict_counts)}",
        f"pending={len(pending_rows)} reject_rows={len(reject_rows)} semantic_pending={len(semantic_pending_rows)}",
        f"evidence_refs={evidence_refs} rows_with_evidence={rows_with_evidence}",
        f"drafts={len(drafts_all)} drafts_non_exempt={len(drafts_non_exempt)}",
        f"consistent={len(consistent)} inconsistent={len(inconsistent)} evidence_only_issues={len(evidence_only_issues)}",
        f"inconsistent_ids={[case.case_id for case in inconsistent]}",
    ]
    LOG_PATH.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    # -- 10. stdout：关键数字（退出码 0；报告与 CSV 已落盘）
    print("=" * 72)
    print("任务 52 · benchmark：人工基线 vs 本产品（40 例脱敏记录批次）")
    print("=" * 72)
    print(f"[批次] {len(batch)} 例（金标准夹具 89 例中按条款轮转分层选取，规则确定性可复现）")
    print(f"       病区 {dict(sorted(ward_counts.items()))}｜期间 {dict(sorted(period_counts.items()))}")
    print(f"       条款覆盖 {len(clause_counts)}/14｜脱敏记录 {n_records} 份｜排班槽位 {n_slots}｜手术事件 {n_operations}")
    print(f"[人工基线] 结论 = 金标准人工标注 expected_verdict（annotation_source=manual_review）")
    print(f"           判定 {len(batch)} 条：{dict(sorted(baseline_expected.items()))}")
    print(
        f"           耗时 = 明示假设（非实测）：spec/ideas「人工翻 200–400 份病程 2–3 小时」"
        f" → {NOTE_MINUTES_LO:.2f}–{NOTE_MINUTES_HI:.2f} 分钟/份 × {n_records} 份"
        f" = {baseline_minutes_lo:.1f}–{baseline_minutes_hi:.1f} 分钟"
        f"（{baseline_minutes_lo / 60:.2f}–{baseline_minutes_hi / 60:.2f} 小时）"
    )
    print(f"[本产品首跑] 端到端判定（解析+五节点流水线，单轮实测）：{t_pipeline:.3f} s")
    print(f"             落库段（批次+判定行+审计+缓存登记）：{t_persist:.3f} s｜首跑合计：{t_cold_total:.3f} s")
    print(f"             判定行 {len(all_rows)} 条：达标 {verdict_counts[VERDICT_PASS]}／不达标 {verdict_counts[VERDICT_FAIL]}"
          f"／待人工 {verdict_counts[VERDICT_PENDING]}／本期豁免 {verdict_counts[VERDICT_EXEMPT]}")
    print(f"             不可判定（待人工）{len(pending_rows)} 条（其中 CS-R14 语义降级 {len(semantic_pending_rows)} 条、"
          f"拒判行 {len(reject_rows)} 条）｜证据行 {evidence_refs} 条（覆盖 {rows_with_evidence} 行）"
          f"｜整改草稿 {len(drafts_all)} 条（非豁免 {len(drafts_non_exempt)} 条）")
    print(f"             降级批用例 {degraded_cases}/{len(batch)}（未注入语义判定器，CS-R14 如实待人工）")
    print(f"[比对] 一致 {len(consistent)} 条／差异 {len(inconsistent)} 条"
          f"｜结论一致但证据有差异（非门槛项）{len(evidence_only_issues)} 条")
    for case in inconsistent:
        match = matches[case.case_id]
        print(f"       - {case.case_id}（{case.clause_code}）：期望「{case.expected_verdict}」"
              f"实际「{match.actual_verdict or '（无覆盖行）'}」｜{diff_reason(case, match)[:80]}")
    print(f"[增量缓存] 二跑 {t_warm:.3f} s vs 首跑 {t_cold_total:.3f} s → 比值 {cache_ratio:.4f}"
          f"（验收门槛 < 1/5：{'达标' if cache_ratio_ok else '未达标，见报告 §6 口径解释'}）")
    print(f"           命中 {hits}/{len(batch)}｜读回结论与首跑逐条一致：{conclusions_identical}"
          f"｜纯解析段 {t_parse:.3f} s（两跑共有的计时边界）")
    print(f"[产物] {MD_PATH.relative_to(PRODUCT_ROOT)}｜{CSV_PATH.relative_to(PRODUCT_ROOT)}｜"
          f"{LOG_PATH.relative_to(PRODUCT_ROOT)}")
    print(f"退出码 0（规则集版本 {rule_set_version}）")
    return 0


# ---------------------------------------------------------------------------
# 报告渲染（七节：批次构成 / 人工基线 / 本产品实测 / 对比表 / 差异清单 /
#         增量缓存 / 口径与诚实声明）
# ---------------------------------------------------------------------------


def _fmt_minutes(minutes: float) -> str:
    if minutes >= 60:
        return f"{minutes:.1f} 分钟（≈ {minutes / 60:.2f} 小时）"
    return f"{minutes:.1f} 分钟"


def render_markdown(**ctx) -> str:
    batch: list[GoldCase] = ctx["batch"]
    lines: list[str] = []
    add = lines.append

    add("# benchmark：人工基线 vs 本产品 —— 耗时与结论条数比对（任务 52）")
    add("")
    add(f"> 生成方式：`python scripts/benchmark.py`（PYTHONPATH=src）自动产出；重跑一致")
    add(f"> （选取规则确定性、无随机数；计时为当轮实测值，逐轮会有毫秒级波动）。")
    add(f"> 运行环境：Python {platform.python_version()} · {platform.platform()}。")
    add(f"> 规则集版本：`{ctx['rule_set_version']}`。")
    add("")

    # ① 批次构成
    add("## ① 批次构成（40 例脱敏记录）")
    add("")
    add(f"- **来源**：`tests/gold/cases/*.json` 金标准夹具共 {ctx['gold_total']} 例"
        f"（{'、'.join(ctx['sessions'])} 共 {len(ctx['sessions'])} 个标注会话；"
        "`annotation_source` 恒为 `manual_review`，加载经 `gold/schema.py` 全量校验）。")
    add("- **选取规则（可复现，写死在脚本 `select_batch`）**：按条款分层、层内按 case_id")
    add("  字典序的轮转抽样（round-robin）——每轮从每个条款组取 1 例，取满 40 例为止；")
    add("  不使用随机数。该规则保证 14 个条款全覆盖且名额均衡（大条款 CS-R01 不挤占小条款）。")
    add("- **构成断言（脚本内硬断言，不满足即失败）**：跨 ≥2 病区、覆盖 ≥2 期间、条款覆盖 14/14。")
    add("")
    add("| 维度 | 分布 |")
    add("|---|---|")
    add(f"| 病区 | {json.dumps(dict(sorted(ctx['ward_counts'].items())), ensure_ascii=False)}（合计 {len(batch)} 例） |")
    add(f"| 期间 | {json.dumps(dict(sorted(ctx['period_counts'].items())), ensure_ascii=False)} |")
    add(f"| 条款 | {json.dumps(dict(sorted(ctx['clause_counts'].items())), ensure_ascii=False)}（14/14 覆盖） |")
    add(f"| 正负样本 | {json.dumps(dict(sorted(ctx['negative_counts'].items())), ensure_ascii=False)} |")
    add(f"| 标注人角色 | {json.dumps(dict(sorted(ctx['role_counts'].items())), ensure_ascii=False)} |")
    add(f"| 输入切片 | 脱敏记录 {ctx['n_records']} 份、排班槽位 {ctx['n_slots']} 条、手术事件 {ctx['n_operations']} 个 |")
    add("")
    add(f"40 例逐例清单（case_id / 病区 / 期间 / 条款 / 人工标注 / 机器结论 / 是否一致 / 差异原因）：")
    add(f"`reports/benchmark-detail.csv`（本脚本落盘，机器可读）。")
    add("")

    # ② 人工基线
    add("## ② 人工基线（结论来源与计时假设）")
    add("")
    add("**结论来源 = 金标准人工标注**（不是机器自产，也不是本次补标）：")
    add("")
    add("- 每例的 `expected_verdict` 由标注人**逐条读原始导出后手工判定**；标注口径见")
    add("  `tests/gold/README.md`：夹具由人工标注、`annotation_source` 恒为 `manual_review`、")
    add("  每例带标注人角色 / 标注时间 / 判读理由（`annotator_note`），依据经 `BasisIndex`")
    add("  回指《医疗质量安全核心制度要点》原文（国卫医发〔2018〕8号）。")
    add("- 标注人角色（本批 40 例）：" + json.dumps(dict(sorted(ctx["role_counts"].items())), ensure_ascii=False)
    + "——即「临床科室质控员标注 → 科主任复核抽审 → 医务科质控岗仲裁」的院内质控链路；")
    add("  会话标注背景示例（S1 `annotation_note` 原文）：「2026-03 WARD01 病区查房频次批次标注：")
    add("  由临床科室质控员逐条读当月病区执行记录导出与排班表后手工判定，科主任抽复核。」")
    add(f"- 判定条数口径：**每例按制度口径应给出 1 条判定**（该例条款的期望结论），共 {len(batch)} 条；")
    add("  期望结论分布：" + json.dumps(dict(sorted(ctx["baseline_expected"].items())), ensure_ascii=False) + "。")
    add("  （机器判定行是记录 / 分组粒度的全量产物，与用例级基线的对齐比较见 §④。）")
    add("")
    add("**耗时 = 明示假设（项目立项口径换算，不是本次实测）**：")
    add("")
    for source in MANUAL_TIME_SOURCES:
        add(f"> {source}")
    add("")
    add(f"换算：2–3 小时（120–180 分钟）÷ 200–400 份病程 → 单份 **{NOTE_MINUTES_LO:.2f}–{NOTE_MINUTES_HI:.2f} 分钟**")
    add(f"（最快 = 120 分钟 ÷ 400 份；最慢 = 180 分钟 ÷ 200 份）。本批含 {ctx['n_records']} 份脱敏记录，")
    add(f"人工基线耗时区间 = **{_fmt_minutes(ctx['baseline_minutes_lo'])} – {_fmt_minutes(ctx['baseline_minutes_hi'])}**。")
    add("")
    add("不编造精确到分钟的假数字：以上区间是立项假设的线性换算，真实人工耗时受记录厚度、")
    add("质控员熟练度、口径争议影响，本脚本不安排也不引用任何「实测人工计时」。")
    add("")

    # ③ 本产品实测
    add("## ③ 本产品实测（同一批 40 例，真跑）")
    add("")
    add("运行方式：逐例 `engine.pipeline.run_case(case.input)`（金标准 input 形态直喂，")
    add("解析 → 实体绑定 → 规则 → 语义 → 汇总五节点），**不注入语义判定器**——CS-R14 按")
    add("降级口径全待人工（spec §9 语义通道降级，与 gold-matrix 语义子集同口径），如实计入")
    add("不可判定。计时 `time.perf_counter`，单轮（报告注明；重跑波动为毫秒级）。")
    add("")
    add("| 指标 | 数值 | 口径 |")
    add("|---|---|---|")
    add(f"| 端到端判定耗时（解析 + 五节点流水线） | **{ctx['t_pipeline']:.3f} s** | 40 例合计，单轮实测 |")
    add(f"| 落库段耗时（批次 + 判定行 + 逐行审计 + 缓存键登记） | {ctx['t_persist']:.3f} s | SQLite 单文件，批次级事务 |")
    add(f"| 首跑合计（判定 + 落库） | {ctx['t_cold_total']:.3f} s | §⑥ 缓存对比的分母 |")
    vc = ctx["verdict_counts"]
    add(f"| 判定条数（全部判定行） | **{len(ctx['all_rows'])} 条** | 达标 {vc[VERDICT_PASS]}／不达标 {vc[VERDICT_FAIL]}／"
        f"待人工 {vc[VERDICT_PENDING]}／本期豁免 {vc[VERDICT_EXEMPT]} |")
    add(f"| 不可判定条数（待人工） | **{len(ctx['pending_rows'])} 条** | 其中 CS-R14 语义降级 "
        f"{len(ctx['semantic_pending_rows'])} 条、拒判行（clause_code=\"\"）{len(ctx['reject_rows'])} 条 |")
    add(f"| 证据行条数 | **{ctx['evidence_refs']} 条** | 覆盖 {ctx['rows_with_evidence']} 个判定行（源文件+行号+原文片段） |")
    add(f"| 整改草稿条数 | **{len(ctx['drafts_all'])} 条** | `generate_drafts` 三态分档；其中非豁免档 "
        f"{len(ctx['drafts_non_exempt'])} 条（可自动整改 + 需人工整改） |")
    add(f"| 降级批用例 | {ctx['degraded_cases']}/{len(batch)} | 未注入语义判定器 → CS-R14 待人工（诚实降级） |")
    add("")
    add("条款级达成率摘要（分母只计已判定 = 达标 + 不达标；待人工与本期豁免单列，")
    add("口径同 `engine/verdicts.compliance_by_clause`）：")
    add("")
    add("| 条款 | 达标 | 不达标 | 待人工 | 本期豁免 | 已判定 | 达成率 |")
    add("|---|---|---|---|---|---|---|")
    for code in sorted(ctx["compliance"]):
        stat = ctx["compliance"][code]
        label = code if code else "（拒判）"
        add(f"| {label} | {stat[VERDICT_PASS]} | {stat[VERDICT_FAIL]} | {stat[VERDICT_PENDING]} "
            f"| {stat[VERDICT_EXEMPT]} | {stat['decided']} | {stat['rate']:.2%} |")
    add("")

    # ④ 对比表
    add("## ④ 对比表（耗时压缩比与条数对比）")
    add("")
    t_pipe = ctx["t_pipeline"]
    t_cold = ctx["t_cold_total"]
    lo_min, hi_min = ctx["baseline_minutes_lo"], ctx["baseline_minutes_hi"]
    add("| 对比项 | 人工基线 | 本产品 | 说明 |")
    add("|---|---|---|---|")
    add(f"| 批次 | 同一批 40 例脱敏记录（{ctx['n_records']} 份记录） | 同一批 40 例（`run_case` 真跑） | 输入完全相同 |")
    add(f"| 耗时 | **{lo_min:.1f}–{hi_min:.1f} 分钟**（假设换算区间，见 §②） | **端到端 {t_pipe:.3f} s**（含落库 {t_cold:.3f} s） | "
        f"人工为立项假设、非实测；产品为单轮实测 |")
    add(f"| 耗时压缩比 | — | **≈ {lo_min * 60 / t_pipe:.0f}–{hi_min * 60 / t_pipe:.0f} 倍**（对端到端 {t_pipe:.3f} s）；"
        f"对首跑合计 {t_cold:.3f} s 为 ≈ {lo_min * 60 / t_cold:.0f}–{hi_min * 60 / t_cold:.0f} 倍 | "
        f"区间两端 = 假设的最快/最慢单份耗时 |")
    add(f"| 判定条数（用例级） | {len(batch)} 条（每例 1 条制度口径判定） | 用例级对齐判定 {len(batch)} 例："
        f"覆盖行匹配 {len(ctx['consistent']) + len(ctx['inconsistent'])} 例（一致 {len(ctx['consistent'])}、"
        f"差异 {len(ctx['inconsistent'])}） | 对齐口径 = `gold.matrix.match_case`（与金标准对拍一致） |")
    add(f"| 判定条数（行级，披露） | —（人工不产行级台账） | 全部判定行 {len(ctx['all_rows'])} 条："
        f"达标 {vc[VERDICT_PASS]}／不达标 {vc[VERDICT_FAIL]}／待人工 {vc[VERDICT_PENDING]}／豁免 {vc[VERDICT_EXEMPT]} | "
        f"机器多出条款号 + 依据条文 + 证据行 + 整改草稿（每行可回指） |")
    add(f"| 不可判定显式留白 | 人工基线里「判不了」写在判读理由里 | 待人工 {len(ctx['pending_rows'])} 条独立成行、"
        f"带原因码（E_SEMANTIC_UNAVAILABLE / 拒判原因），不进达成率分母 | 显式拒判优于误判 |")
    add(f"| 每条结论的附加产物 | 无（人工产出为汇总数字） | 证据行 {ctx['evidence_refs']} 条 + 整改草稿 "
        f"{len(ctx['drafts_all'])} 条（非豁免 {len(ctx['drafts_non_exempt'])} 条） | spec §12 惊艳点的「多出」部分 |")
    add("")
    n_consistent = len(ctx["consistent"])
    add(f"一致率（用例级，差异口径见 §⑤）：**{n_consistent}/{len(batch)} = "
        f"{n_consistent / len(batch):.1%}**；差异 {len(ctx['inconsistent'])} 条"
        f"（确定性子集 CS-R01–R13：{len(ctx['det_consistent'])}/{len(ctx['det_cases'])} 例一致；"
        f"语义子集 CS-R14：{len(ctx['sem_consistent'])}/{len(ctx['sem_cases'])} 例一致——"
        f"逐条原因见 §⑤，不调口径凑一致）。")
    add("")

    # ⑤ 差异清单
    add("## ⑤ 差异清单（机器 vs 人工基线，逐条列出）")
    add("")
    if ctx["inconsistent"]:
        add("| case_id | 条款 | 人工期望 | 机器实际 | 匹配层 | 差异原因 |")
        add("|---|---|---|---|---|---|")
        for case in ctx["inconsistent"]:
            match = ctx["matches"][case.case_id]
            actual = match.actual_verdict if match.actual_verdict is not None else "（无覆盖行）"
            add(f"| {case.case_id} | {case.clause_code} | {case.expected_verdict} | {actual} "
                f"| {match.match_tier} | {diff_reason(case, match)} |")
        add("")
        add("差异原因分析（如实列出，不调口径凑一致）：")
        add("")
        r14_diffs = [c for c in ctx["inconsistent"] if c.clause_code == SEMANTIC_CLAUSE_CODE]
        other_diffs = [c for c in ctx["inconsistent"] if c.clause_code != SEMANTIC_CLAUSE_CODE]
        if r14_diffs:
            add(f"- **CS-R14 语义降级（{len(r14_diffs)} 例：{'、'.join(c.case_id for c in r14_diffs)}）**：")
            add("  人工标注给出确定结论（达标），而本次运行按任务口径**不注入语义判定器**——")
            add("  CS-R14 是语义条款（「查房记录是否构成查房」类判读），无判定器时流水线按")
            add("  spec §9 降级口径续跑并全量标「待人工」（E_SEMANTIC_UNAVAILABLE），**不产出任何自动结论**。")
            add("  这正是产品纪律「判不了就显式留白、不猜」的体现：差异来源是**运行配置（降级批）**，")
            add("  不是判定内核误判；配置语义判定器（MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME）后")
            add("  该条款即可出自动结论。同口径可交叉核对 `reports/gold-matrix.md` 语义子集")
            add("  （降级批的 CS-R14 待人工不计入确定性子集门槛）。")
        if other_diffs:
            add(f"- **其他差异（{len(other_diffs)} 例）**：" + "；".join(
                f"{c.case_id}（{c.clause_code}）：{diff_reason(c, ctx['matches'][c.case_id])}" for c in other_diffs))
        else:
            add(f"- 除上述差异外**无其他差异**：确定性子集（CS-R01–R13）{len(ctx['det_consistent'])}/{len(ctx['det_cases'])} 例与人工标注一致。")
    else:
        add("无差异：40 例机器结论与人工基线全部一致。")
    add("")
    if ctx["evidence_only_issues"]:
        add(f"另有 {len(ctx['evidence_only_issues'])} 例**结论一致但证据存在差异**（非门槛项，逐例披露）：")
        add("")
        for case in ctx["evidence_only_issues"]:
            match = ctx["matches"][case.case_id]
            add(f"- {case.case_id}（{case.clause_code}）：" + "；".join(match.evidence_issues))
        add("")

    # ⑥ 增量缓存
    add("## ⑥ 增量缓存表现（同批次二次运行）")
    add("")
    add("流程（走 `store/` 真实仓储，与 `tests/test_store_cache.py` 同口径）：首跑对每例")
    add("`run_case` 判定后落库（批次 `get_or_create` → 判定行 `replace_for_batch` → 逐行审计 →")
    add("`mark_cached` 登记缓存键，键 = sha256(病区|期间|记录内容|规则集版本)）；二跑**重新解析**")
    add("（缓存键依赖记录内容，取数解析必须先发生）→ `compute_cache_key` → `lookup` 命中 →")
    add("**跳过判定与落库整段** → 从库内读回该批次结论（命中路径沿用的就是这些行）。")
    add("")
    add("| 项 | 数值 |")
    add("|---|---|")
    add(f"| 首跑（解析 + 判定 + 落库 + 缓存登记） | **{t_cold:.3f} s**（判定 {t_pipe:.3f} s + 落库 {ctx['t_persist']:.3f} s） |")
    add(f"| 二跑（重新解析 + 键计算 + 查询命中 + 读回结论） | **{ctx['t_warm']:.3f} s** |")
    add(f"| 比值（二跑 ÷ 首跑） | **{ctx['cache_ratio']:.4f}**（验收门槛 < 1/5 = 0.2：{'**达标**' if ctx['cache_ratio_ok'] else '**未达标**'}） |")
    add(f"| 缓存命中 | {ctx['hits']}/{len(batch)}（全部命中，无漏判重算） |")
    add(f"| 结论逐条一致 | 是（库内读回行 vs 首跑判定行，多重集逐字段相等）：{ctx['conclusions_identical']} |")
    add(f"| 纯解析段（两跑共有的计时边界） | {ctx['t_parse']:.3f} s |")
    add(f"| 判定落库段落差（扣除解析后：二跑 {ctx['skipped_segment_warm']:.3f} s vs 首跑 {ctx['skipped_segment_cold']:.3f} s） | "
        f"比值 {ctx['skipped_ratio']:.4f} |")
    add("")
    if ctx["cache_ratio_ok"]:
        add(f"二跑耗时为首跑的 {ctx['cache_ratio']:.1%}，低于 1/5 门槛：**同批重跑的成本主要是「取数解析 + 键查询」，")
        add("判定与落库整段被缓存命中跳过**——月度自查重复运行（同批数据补跑、口径未变的重算）由此近免费。")
    else:
        add(f"**诚实报告：二跑/首跑比值 {ctx['cache_ratio']:.4f} 未达到 < 1/5。** 口径解释：缓存键依赖记录内容，")
        add("所以取数解析必须先发生（本批纯解析段 " + f"{ctx['t_parse']:.3f} s" + "），缓存跳过的是其后的「判定 → 落库」整段")
        add("（" + f"{ctx['skipped_segment_cold']:.3f} s" + "）。当批次很小、解析与键查询占二跑主导时，整体比值受限于")
        add("解析耗时；扣除解析段后，判定落库段的落差为 " + f"{ctx['skipped_ratio']:.4f}" + "。此口径与 store 层")
        add("`tests/test_store_cache.py` 的计时边界说明一致（该测试在 2700 条规模数据上验证全量比值 < 1/5）。")
    add("")
    add(f"状态库：`logs/benchmark_cache.db`（每次运行重建，首跑必为冷缓存；缓存键随规则集版本")
    add("变化自然失效的口径见 `store/cache.py`，本脚本不改其实现）。")
    add("")

    # ⑦ 口径与诚实声明
    add("## ⑦ 口径与诚实声明")
    add("")
    add("**哪些是实测、哪些是假设：**")
    add("")
    add("- 实测：本产品端到端判定耗时、落库耗时、判定 / 不可判定 / 证据行 / 草稿条数、")
    add("  用例级一致 / 差异条数、二跑缓存耗时与比值、读回结论一致性——全部来自本脚本对")
    add("  真实产品代码（`engine/pipeline.run_case`、`store/*`、`reporting/drafts`、")
    add("  `gold/matrix.match_case`）的单轮真跑，计时 `time.perf_counter`。")
    add("- 假设：人工基线耗时（" + f"{lo_min:.1f}–{hi_min:.1f} 分钟" + "）是 spec.md §12 / ideas.md")
    add("  「人工翻 200–400 份病程（2–3 小时）」的线性换算，**是项目立项假设，不是本次实测**；")
    add("  报告不编造精确到分钟的假数字，只给区间并写明出处（§②）。")
    add("")
    add("**R14 降级口径：** 本次运行未注入语义判定器，CS-R14（语义条款）按 spec §9 降级为")
    add("全待人工（E_SEMANTIC_UNAVAILABLE），差异清单中的人工「达标」vs 机器「待人工」由此产生——")
    add("属运行配置的诚实降级，不是内核误判；与 `reports/gold-matrix.md` 语义子集口径一致、可交叉核对。")
    add("")
    add("**未实连范围：** 本批输入为金标准脱敏切片（患者标识一律「脱敏样例-XXXX」占位），")
    add("未连接真实 HIS / EMR / 排班系统；取数适配层（adapters/）的实连验收不在本任务范围。")
    add("")
    add(f"**规模边界：** 本批 40 例 / {ctx['n_records']} 份记录小于惊艳点所述「200–400 份病程」的月度全量场景，")
    add("故本报告的压缩比是**同批小样本的可复核数字**，不直接等于「2–3 小时 → 3 分钟」的全量验证；")
    add("全量规模底座的性能基线另见 `reports/perf-baseline.json`（任务 50，由规模任务维护，")
    add("本报告不改动该文件）。")
    add("")
    add("**比对口径：** 拒判行（clause_code=\"\"）按 subject_id / 证据 record_id 匹配判定对象，")
    add("非拒判行先按用例条款过滤再按判定对象覆盖匹配——与金标准对拍（`gold/matrix.py`）同一口径；")
    add("差异逐条落 `reports/benchmark-detail.csv` 与本报告 §⑤，不调口径凑一致。")
    add("")
    add("**并行产物边界：** 本脚本只写 `reports/benchmark*`、`logs/benchmark*` 与自身；")
    add("reports/ 下 gold-matrix / stress / perf 等他任务产物未改动。")
    add("")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
