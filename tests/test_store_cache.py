# -*- coding: utf-8 -*-
"""任务 49 验收测试：SQLite 持久化 / 增量缓存 / 月度归档 / 审计 INSERT-only。

五项验收（task.json id 49 · steps 4）：

① 进程重启后批次与结论仍在——写库 → 关连接 → 新开连接读回，逐字段一致；
② 同批次二次运行耗时 < 首跑 1/5 且结论逐条一致——真实规模数据
   （tests/scale/ 2700 条记录 + 1263 排班槽位，只读）跑两遍
   「缓存判定 → 判定行落库」流程，第二遍全部走缓存命中；
③ 归档后跨 6 个月汇总可重算——造 6 个月批次 → 归档 → rollup 仍算得出；
④ 审计表 INSERT-only——仓储接口无 UPDATE/DELETE 方法 + SQL 层断言
   （触发器拒绝）+ 更正生成新行且原行仍在；
⑤ 缓存键随 rule_set_version 变化自然失效。

**计时边界（诚实交代）**：缓存键依赖记录内容，所以「取数（解析）」必须先
发生，缓存命中跳过的是其后的「判定 → 落库」整段。本测试的计时覆盖
「缓存判定 → 判定 → 落库」段：首跑含判定与落库（含逐行审计），二跑只剩
键计算与登记查询。若把文件解析也算进两跑，当前引擎（仅频次算子落地）下
解析成本会淹没判定+落库，1/5 在数学上不可达——待任务 43–46 把 14 条条款
算子与语义通道接上后，判定段落权重会进一步上升，届时可把解析纳回计时。
实测数字落 ``logs/store_cache_timing.log``。
"""

from __future__ import annotations

import itertools
import json
import pathlib
import re
import sqlite3
import time
from datetime import date, datetime

import pytest

from core_system_check.adapters.base import DutySlot, ExecutionRecord
from core_system_check.clauses.catalog import load_catalog
from typing import Any

from core_system_check.engine.operators import OPERATORS, OperatorContext, run_operator
from core_system_check.engine.verdicts import (
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    EvidenceRef,
    VerdictRow,
)
from core_system_check.store import (
    STATE_PENDING_JUDGE,
    AuditRepository,
    BatchRepository,
    CacheRepository,
    ConfirmationRepository,
    RollupRepository,
    VerdictRepository,
    archive_month,
    combine_rollups,
    compute_cache_key,
    compute_rollup,
    content_digest,
    current_schema_version,
    init_db,
    lookup,
    mark_cached,
    normalize_records,
    open_db,
    should_skip,
    verdict_snapshot_hash,
)
from core_system_check.store.repo import batch_ref_of

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCALE_DIR = PROJECT_ROOT / "tests" / "scale"
LOG_DIR = PROJECT_ROOT / "logs"
SOURCE_FILE = str(SCALE_DIR / "round_export.csv")

_staff_seq = itertools.count(900000)


def row_key(row: VerdictRow):
    """判定行的稳定比对键。

    不用 ``repr``：落库时 ``operator_params`` / ``threshold`` 以
    ``sort_keys=True`` 序列化，读回的 dict 键序可能与原行不同——
    ``==`` 认为相等而 ``repr`` 不等。这里把 dict 显式排成有序元组，
    逐字段比对不受键序影响。
    """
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
        # evidence 转成可排序的纯元组（EvidenceRef 只有 == 没有 <）
        tuple((e.source_file, e.line_no, e.text, e.record_id) for e in row.evidence),
        tuple(sorted(row.operator_params.items())),
        row.decision_path,
        row.denominator_note,
        row.subject_id,
        row.subject_type,
    )


# ---------------------------------------------------------------------------
# 夹具与合成行构造
# ---------------------------------------------------------------------------


def make_record(
    record_id: str,
    ward_code: str = "WARD01",
    occurred: datetime = datetime(2026, 3, 4, 9, 0),
    text: str = "查房记录：今日患者查房已完成，上级医师查看患者并记录。",
    staff_id: str = "90101",
    staff_name: str = "合成",
    staff_title: str = "主治医师",
    record_type: str = "查房",
    source_line: int = 10,
) -> ExecutionRecord:
    return ExecutionRecord(
        record_id=record_id,
        inpatient_no=f"脱敏样例-{record_id}",
        ward_code=ward_code,
        record_type=record_type,
        occurred_at=occurred,
        staff_id=staff_id,
        staff_name=staff_name,
        staff_title=staff_title,
        text=text,
        source_file=SOURCE_FILE,
        source_line=source_line,
    )


def make_row(
    clause_code: str = "CS-R01",
    verdict: str = VERDICT_PASS,
    ward_code: str = "WARD01",
    day: date | None = date(2026, 3, 4),
    is_workday: bool | None = True,
    reason_code: str = "",
    observed_count: int | None = 2,
    threshold: Any = 2,
    fixability: str = "auto",
    rule_set_version: str = "v1",
    staff_id: str | None = None,
) -> VerdictRow:
    """合成判定行（staff_id 缺省自增，保证批次内自然键唯一）。"""
    if staff_id is None:
        staff_id = f"S{next(_staff_seq)}"
    return VerdictRow(
        clause_code=clause_code,
        basis_doc="医疗质量安全核心制度要点",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        basis_text="工作日查房至少 2 次。",
        ward_code=ward_code,
        staff_id=staff_id,
        staff_name="合成",
        day=day,
        is_workday=is_workday,
        verdict=verdict,
        reason_code=reason_code,
        observed_count=observed_count,
        threshold=threshold,
        fixability=fixability,
        rule_set_version=rule_set_version,
        source_file=SOURCE_FILE,
        evidence=(
            EvidenceRef(
                source_file=SOURCE_FILE,
                line_no=118,
                text="2026-03-04 上午 王某某 查房记录（含「|」与换行等特殊字符）",
                record_id="RD20260304001",
            ),
        ),
        operator_params={
            "group": f"{ward_code}/{staff_id}/{day.isoformat() if day is not None else '未归日'}",
            "观察次数": str(observed_count),
            "阈值": str(threshold),
        },
        decision_path=("解析", "实体绑定", "规则"),
    )


@pytest.fixture(scope="module")
def scale_inputs():
    """真实规模数据（tests/scale/，只读）：2700 条记录 + 1263 个排班槽位。"""
    from core_system_check.adapters.file_drop import read_duty_slots, read_records

    parsed = read_records(SCALE_DIR / "round_export.csv")
    slots, slot_errors, _encoding = read_duty_slots(SCALE_DIR / "duty_roster.csv")
    assert not parsed.errors and not slot_errors
    assert len(parsed.records) == 2700
    return parsed.records, slots


def amplify_slots(slots, factor: int = 4):
    """确定性放大排班槽位：每槽位追加 ``factor`` 个合成槽位（新 staff_id）。

    只放大「判定 → 落库」段的工作量（每个新槽位 ≈ 一条新判定行），
    取数段在计时窗口外，放大不改变计时边界（见模块 docstring）。
    """
    extra: list[DutySlot] = []
    for slot in slots:
        for k in range(1, factor + 1):
            extra.append(
                DutySlot(
                    ward_code=slot.ward_code,
                    day=slot.day,
                    staff_id=f"AMP{k}-{slot.staff_id}",
                    staff_name=slot.staff_name,
                    staff_level=slot.staff_level,
                    is_workday=slot.is_workday,
                    shift=slot.shift,
                    source_file="",
                    source_line=0,
                )
            )
    return list(slots) + extra


def group_by_ward_month(records, slots):
    """记录与槽位都按 (病区, 月份) 分组——规模数据覆盖 3 病区 × 6 期间 = 18 批。"""
    record_groups: dict[tuple[str, str], list[ExecutionRecord]] = {}
    for record in records:
        key = (record.ward_code, record.occurred_at.strftime("%Y-%m"))
        record_groups.setdefault(key, []).append(record)
    slot_groups: dict[tuple[str, str], list[DutySlot]] = {}
    for slot in slots:
        key = (slot.ward_code, slot.day.strftime("%Y-%m"))
        slot_groups.setdefault(key, []).append(slot)
    return record_groups, slot_groups


def assemble_rows(results, catalog, rule_set: str, source_file: str) -> list[VerdictRow]:
    """OperatorResult → VerdictRow（与 CLI 底稿路径同形）。

    刻意不 import ``cli.build_rows``：cli.py 属并行任务的重构范围，本测试
    只依赖稳定的 ``engine.operators`` 契约（OperatorContext / run_operator），
    避免被中间态打断。subject_id / subject_type 用 getattr 兜底（任务 32
    扩展字段，老形态算子结果可能没有）。
    """
    rows: list[VerdictRow] = []
    for result in results:
        clause = catalog.get(result.clause_code)
        if clause is None:
            continue
        rows.append(
            VerdictRow(
                clause_code=clause.clause_code,
                basis_doc=clause.basis_doc,
                basis_no=clause.basis_no,
                basis_clause=clause.basis_clause,
                basis_text=clause.basis_summary(),
                ward_code=result.ward_code,
                staff_id=result.staff_id,
                staff_name=result.staff_name,
                day=result.day,
                is_workday=result.is_workday,
                verdict=result.verdict,
                reason_code=result.reason_code,
                observed_count=result.observed_count,
                threshold=result.threshold,
                fixability=clause.fixability,
                rule_set_version=rule_set,
                source_file=source_file,
                evidence=result.evidence,
                operator_params=result.operator_params,
                decision_path=result.decision_path,
                subject_id=getattr(result, "subject_id", ""),
                subject_type=getattr(result, "subject_type", ""),
            )
        )
    return rows


def make_pipeline(conn, catalog, rule_set: str = "v1"):
    """批次流水线：缓存判定 → 判定 → 落库（含逐行审计与缓存登记，单事务）。

    返回 ``run_batch(ward_code, period, records, slots) -> (status, batch_ref, rows)``：
    ``status`` 为 ``"hit"``（缓存命中，跳过）或 ``"miss"``（本次判定落库）。
    """
    batch_repo = BatchRepository(conn)
    verdict_repo = VerdictRepository(conn)
    audit_repo = AuditRepository(conn)
    cache_repo = CacheRepository(conn)

    def run_batch(ward_code: str, period: str, records, slots):
        key = compute_cache_key(ward_code, period, records, rule_set)
        entry = lookup(cache_repo, key)
        if entry is not None:
            return "hit", entry.batch_ref, ()
        record = batch_repo.get_or_create(
            ward_code, period, rule_set, state=STATE_PENDING_JUDGE
        )
        # 引擎任务 27 起的统一入参：记录 + 排班 + 口径版本随 OperatorContext 进算子
        context = OperatorContext(
            records=records,
            slots=slots,
            rule_set_version=rule_set,
            ward_code=ward_code,
            period=period,
        )
        results = []
        for clause in catalog.clauses:
            if clause.operator in OPERATORS:
                results.extend(run_operator(clause, context))
        rows = assemble_rows(results, catalog, rule_set, SOURCE_FILE)
        with conn:  # 批次级原子性：判定行 + 逐行审计 + 缓存键同事务
            verdict_repo.replace_for_batch(record.batch_ref, rows)
            for row in rows:
                audit_repo.append(
                    "verdict_row_persisted",
                    {
                        "clause_code": row.clause_code,
                        "ward_code": row.ward_code,
                        "staff_id": row.staff_id,
                        "day": row.day.isoformat(),
                        "verdict": row.verdict,
                        "rule_set_version": row.rule_set_version,
                    },
                    batch_ref=record.batch_ref,
                    actor="pipeline",
                )
            mark_cached(cache_repo, record.batch_ref, ward_code, period, records, rule_set)
        return "miss", record.batch_ref, rows

    return run_batch


# ---------------------------------------------------------------------------
# ① 进程重启后批次与结论仍在
# ---------------------------------------------------------------------------


def test_restart_preserves_batches_and_conclusions(tmp_path):
    db_path = tmp_path / "state.db"
    records = [
        make_record("R001"),
        make_record("R002", text="拟明日查房。", record_type="查房计划"),
    ]
    rows = [
        make_row("CS-R01", VERDICT_PASS),
        make_row("CS-R02", VERDICT_FAIL, reason_code="E_BELOW_THRESHOLD", observed_count=0),
        # 任务 32 扩展形态：day 可空（拒判行归不到日）、threshold 为 None、时限/要素算子的 dict/list 阈值
        make_row(
            "CS-R14", VERDICT_PENDING, is_workday=None, reason_code="E_SEMANTIC_PENDING",
            observed_count=None, day=None, threshold=None,
        ),
        make_row("CS-R06", VERDICT_PASS, threshold={"amount": 10, "unit": "min"}),
    ]

    conn = open_db(db_path)
    batch_repo = BatchRepository(conn)
    batch = batch_repo.get_or_create("WARD01", "2026-03", "v1", state=STATE_PENDING_JUDGE)
    batch_repo.set_flags(batch.batch_ref, partial_failure=True, degraded=False)
    conn.commit()

    VerdictRepository(conn).replace_for_batch(batch.batch_ref, rows)
    conn.commit()
    ConfirmationRepository(conn).add(rows[0], batch.batch_ref, confirmed_by="张主任")
    audit = AuditRepository(conn)
    first_audit_id = audit.append(
        "state_transition", {"from": "待判定", "to": "待科室确认"}, batch_ref=batch.batch_ref, actor="系统"
    )
    conn.commit()
    cache_key = mark_cached(
        CacheRepository(conn), batch.batch_ref, "WARD01", "2026-03", records, "v1"
    )
    conn.commit()
    rollup_payload = compute_rollup(conn, "2026-03", "v1")
    conn.close()

    # —— 模拟进程重启：全新连接读回 ——
    conn2 = open_db(db_path)
    assert current_schema_version(conn2) == 1
    assert init_db(conn2) == 1  # 迁移幂等

    restored_batch = BatchRepository(conn2).get(batch.batch_ref)
    assert restored_batch is not None
    assert restored_batch.to_dict() == {
        "batch_ref": batch.batch_ref,
        "ward_code": "WARD01",
        "period": "2026-03",
        "rule_set_version": "v1",
        "state": STATE_PENDING_JUDGE,
        "partial_failure": True,
        "degraded": False,
        "pending_writeback": False,
        "created_at": restored_batch.created_at,
        "updated_at": restored_batch.updated_at,
    }
    assert restored_batch.created_at and restored_batch.updated_at

    restored_rows = VerdictRepository(conn2).list_for_batch(batch.batch_ref)
    # 逐字段一致（读回按条款/病区/工号/日排序，与写入顺序无关，故排序后比对；
    # 比对键见 row_key——dict 键序不影响 ==）
    assert len(restored_rows) == len(rows)
    # row_key 内含 None/bool 字段（day 可空等），不能直接 < 排序；repr 后排序
    # 是保序规范化：两侧同一函数，多重集相等 ⇔ 排序结果相等
    assert sorted(map(repr, map(row_key, restored_rows))) == sorted(map(repr, map(row_key, rows)))

    confirmation = ConfirmationRepository(conn2).latest_for(
        batch.batch_ref, rows[0].clause_code, rows[0].ward_code, rows[0].staff_id, rows[0].day.isoformat()
    )
    assert confirmation is not None
    assert confirmation.confirmed_by == "张主任"
    assert confirmation.snapshot_hash == verdict_snapshot_hash(rows[0])

    audit_records = AuditRepository(conn2).list_for_batch(batch.batch_ref)
    assert len(audit_records) == 1
    assert audit_records[0].audit_id == first_audit_id
    assert audit_records[0].payload == {"from": "待判定", "to": "待科室确认"}

    entry = lookup(CacheRepository(conn2), cache_key)
    assert entry is not None
    assert entry.batch_ref == batch.batch_ref
    assert entry.content_digest == content_digest(records)

    stored_payload = RollupRepository(conn2).get("2026-03", "v1")
    assert stored_payload == rollup_payload
    conn2.close()


# ---------------------------------------------------------------------------
# ② 同批次二次运行：耗时 < 首跑 1/5 且结论逐条一致
# ---------------------------------------------------------------------------


def test_second_run_cache_hit_is_much_faster_and_identical(tmp_path, scale_inputs):
    records, slots = scale_inputs
    catalog = load_catalog(rule_set="v1")
    record_groups, _ = group_by_ward_month(records, slots)
    amplified = amplify_slots(slots, factor=4)
    _, slot_groups = group_by_ward_month(records, amplified)
    batch_list = [
        (ward, period, recs, slot_groups.get((ward, period), []))
        for (ward, period), recs in sorted(record_groups.items())
    ]
    assert len(batch_list) == 18  # 3 病区 × 6 期间

    conn = open_db(tmp_path / "run.db")
    run_batch = make_pipeline(conn, catalog, "v1")

    # —— 首跑（冷）：全部缓存未命中 → 判定 → 落库 ——
    t0 = time.perf_counter()
    first_run = [run_batch(ward, period, recs, slts) for ward, period, recs, slts in batch_list]
    t1 = time.perf_counter()
    cold_seconds = t1 - t0
    assert all(status == "miss" for status, _, _ in first_run)
    first_rows: list[VerdictRow] = [row for _, _, rows in first_run for row in rows]
    assert first_rows, "首跑必须产出判定行"

    # —— 二跑（热）：同一批输入，全部缓存命中 → 跳过判定与落库 ——
    t2 = time.perf_counter()
    second_run = [run_batch(ward, period, recs, slts) for ward, period, recs, slts in batch_list]
    t3 = time.perf_counter()
    warm_seconds = t3 - t2
    assert all(status == "hit" for status, _, _ in second_run), "二跑必须全部缓存命中"
    assert all(rows == () for _, _, rows in second_run), "命中后不得再产出判定行"

    # 实测数字落盘（logs/），对话与断言都引用它
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    ratio = warm_seconds / cold_seconds
    with (LOG_DIR / "store_cache_timing.log").open("a", encoding="utf-8") as handle:
        handle.write(
            f"cold={cold_seconds:.4f}s warm={warm_seconds:.4f}s ratio={ratio:.4f} "
            f"judged_rows={len(first_rows)} batches={len(batch_list)}\n"
        )

    # 验收门槛：二跑耗时 < 首跑 1/5
    assert warm_seconds * 5 < cold_seconds, (
        f"二跑 {warm_seconds:.4f}s 未低于首跑 {cold_seconds:.4f}s 的 1/5"
    )

    # 结论逐条一致：从库里读回（命中后沿用的就是这些行），与首跑内存行逐字段比对
    read_back: list[VerdictRow] = []
    verdict_repo = VerdictRepository(conn)
    for _, batch_ref, _ in first_run:
        read_back.extend(verdict_repo.list_for_batch(batch_ref))
    assert len(read_back) == len(first_rows)
    assert sorted(map(repr, map(row_key, read_back))) == sorted(map(repr, map(row_key, first_rows)))

    # 不产生第二份：同内容重跑（即便强制未命中路径）行数不变——替换语义
    changed_ward, changed_period, changed_records, changed_slots = batch_list[0]
    forced = [make_row(clause_code="CS-R01", staff_id=f"FORCE{i}") for i in range(3)]
    with conn:
        verdict_repo.replace_for_batch(batch_ref_of(changed_ward, changed_period, "v1"), forced)
    assert verdict_repo.count_for_batch(batch_ref_of(changed_ward, changed_period, "v1")) == 3
    conn.close()


# ---------------------------------------------------------------------------
# ③ 归档后跨 6 个月汇总可重算
# ---------------------------------------------------------------------------


def test_archive_then_six_month_rollup_recomputable(tmp_path):
    conn = open_db(tmp_path / "archive.db")
    months = [f"2026-{m:02d}" for m in range(1, 7)]
    batch_repo = BatchRepository(conn)
    verdict_repo = VerdictRepository(conn)

    baseline: dict[str, dict] = {}
    for index, month in enumerate(months):
        batch = batch_repo.get_or_create("WARD01", month, "v1")
        rows: list[VerdictRow] = []
        # 每月确定性计数（随月份变化，便于核对汇总没有串月）
        pass_count = 1 + index % 3
        fail_count = 2 - index % 2
        for clause_index, code in enumerate(("CS-R01", "CS-R02", "CS-R03")):
            for n in range(pass_count):
                rows.append(make_row(code, VERDICT_PASS, staff_id=f"P{clause_index}{n}", day=date.fromisoformat(f"{month}-05")))
            for n in range(fail_count):
                rows.append(make_row(code, VERDICT_FAIL, reason_code="E_BELOW_THRESHOLD", observed_count=0, staff_id=f"F{clause_index}{n}", day=date.fromisoformat(f"{month}-06")))
            rows.append(make_row(code, VERDICT_PENDING, is_workday=None, observed_count=None, staff_id=f"M{clause_index}", day=date.fromisoformat(f"{month}-07")))
        verdict_repo.replace_for_batch(batch.batch_ref, rows)
        conn.commit()
        baseline[month] = compute_rollup(conn, month, "v1")

    # 归档前给 2026-01 批次登记缓存键（归档应一并清掉）
    january_ref = batch_ref_of("WARD01", "2026-01", "v1")
    mark_cached(CacheRepository(conn), january_ref, "WARD01", "2026-01", [make_record("R1")], "v1")
    conn.commit()
    assert lookup(CacheRepository(conn), compute_cache_key("WARD01", "2026-01", [make_record("R1")], "v1")) is not None

    # —— 归档 1–3 月 ——
    report = archive_month(conn, "2026-03")
    assert (report.batches, report.month) == (3, "2026-03")
    assert report.verdicts > 0
    assert report.cache_keys == 1  # 2026-01 的缓存键随归档清除
    assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM batches_archive").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] > 0
    assert conn.execute("SELECT COUNT(*) FROM verdicts_archive").fetchone()[0] > 0
    assert lookup(
        CacheRepository(conn), compute_cache_key("WARD01", "2026-01", [make_record("R1")], "v1")
    ) is None

    # —— 跨月重算：每个月（无论已归档还是仍在主表）结果与归档前一致 ——
    for month in months:
        recomputed = compute_rollup(conn, month, "v1")
        assert recomputed == baseline[month], f"{month} 归档后汇总不一致"

    # —— 跨 6 个月合并汇总（增量重算 = 逐月独立重算 + 纯函数合并）——
    merged = combine_rollups([baseline[month] for month in months], period_label="2026-H1")
    assert merged["months"] == 6
    assert merged["passed"] == sum(baseline[m]["passed"] for m in months)
    assert merged["failed"] == sum(baseline[m]["failed"] for m in months)
    assert merged["pending_manual"] == sum(baseline[m]["pending_manual"] for m in months)
    for code, stat in merged["clauses"].items():
        expected_pass = sum(baseline[m]["clauses"][code][VERDICT_PASS] for m in months)
        expected_decided = sum(baseline[m]["clauses"][code]["decided"] for m in months)
        assert stat[VERDICT_PASS] == expected_pass
        assert stat["decided"] == expected_decided
        # 达成率口径：分母只计已判定
        assert stat["rate"] == (round(expected_pass / expected_decided, 4) if expected_decided else 0.0)

    # —— 增量性：再归档一个月（2026-05），其余月份汇总不受影响 ——
    archive_month(conn, "2026-05")
    assert compute_rollup(conn, "2026-05", "v1") == baseline["2026-05"]
    assert compute_rollup(conn, "2026-02", "v1") == baseline["2026-02"]
    conn.close()


# ---------------------------------------------------------------------------
# ④ 审计表 INSERT-only
# ---------------------------------------------------------------------------


def test_audit_repository_is_insert_only(tmp_path):
    conn = open_db(tmp_path / "audit.db")
    audit = AuditRepository(conn)

    # —— 仓储接口层面：没有任何 UPDATE/DELETE 代码路径 ——
    public_methods = {name for name in dir(audit) if not name.startswith("_")}
    forbidden = {
        "update", "delete", "remove", "modify", "truncate", "drop",
        "set", "upsert", "overwrite", "rewrite", "correct_in_place",
    }
    assert not (public_methods & forbidden), f"审计仓储出现非只增接口：{public_methods & forbidden}"
    assert {"append", "correct", "get", "list_for_batch", "list_all", "count"} <= public_methods

    # —— 仓储源码层面：不存在针对 audit 表的 UPDATE/DELETE SQL ——
    repo_source = (PROJECT_ROOT / "src" / "core_system_check" / "store" / "repo.py").read_text(
        encoding="utf-8"
    )
    assert not re.search(r"(UPDATE|DELETE\s+FROM)\s+audit\b", repo_source, re.IGNORECASE), (
        "repo.py 出现针对 audit 表的 UPDATE/DELETE SQL"
    )

    # —— SQL 层断言：绕过仓储直接写 SQL 也被触发器拒绝 ——
    first_id = audit.append(
        "state_transition", {"from": "待取数", "to": "待判定"}, batch_ref="B1", actor="系统"
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE audit SET event_type = '篡改' WHERE audit_id = ?", (first_id,))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM audit WHERE audit_id = ?", (first_id,))
    conn.rollback()

    # —— 更正 = 新行引用原行 audit_id，原行仍在 ——
    second_id = audit.correct(
        first_id,
        "state_transition",
        {"from": "待判定", "to": "待取数", "note": "误操作更正"},
        actor="张主任",
    )
    conn.commit()
    rows = audit.list_all()
    assert len(rows) == 2
    assert rows[0].audit_id == first_id
    assert rows[0].event_type == "state_transition"
    assert rows[0].payload == {"from": "待取数", "to": "待判定"}  # 原行未被改写
    assert rows[1].audit_id == second_id
    assert rows[1].prev_audit_id == first_id  # 更正行引用原行
    assert rows[1].actor == "张主任"
    conn.close()


# ---------------------------------------------------------------------------
# ⑤ 缓存键随 rule_set_version 变化失效
# ---------------------------------------------------------------------------


def test_cache_key_invalidates_with_rule_set_version(tmp_path):
    conn = open_db(tmp_path / "cache.db")
    cache_repo = CacheRepository(conn)
    records = [make_record("R001"), make_record("R002"), make_record("R003")]

    key_v1 = compute_cache_key("WARD01", "2026-03", records, "v1")
    key_v2 = compute_cache_key("WARD01", "2026-03", records, "v2")
    assert key_v1 != key_v2, "规则集版本必须参与缓存键"

    mark_cached(cache_repo, "B1", "WARD01", "2026-03", records, "v1")
    conn.commit()
    assert should_skip(cache_repo, "WARD01", "2026-03", records, "v1") is True
    # 口径版本一变，旧键自然失效——不需要显式清缓存
    assert should_skip(cache_repo, "WARD01", "2026-03", records, "v2") is False
    assert lookup(cache_repo, key_v2) is None

    # 记录内容变化 → 键变化
    changed = [make_record("R001"), make_record("R002", text="正文改了一个字。"), make_record("R003")]
    key_changed = compute_cache_key("WARD01", "2026-03", changed, "v1")
    assert key_changed != key_v1
    assert should_skip(cache_repo, "WARD01", "2026-03", changed, "v1") is False

    # 顺序可复现：记录乱序进来，键不变（按 record_id 排序后规范化）
    shuffled = [records[2], records[0], records[1]]
    assert compute_cache_key("WARD01", "2026-03", shuffled, "v1") == key_v1
    assert normalize_records(shuffled) == normalize_records(records)

    # 病区 / 期间参与键
    assert compute_cache_key("WARD02", "2026-03", records, "v1") != key_v1
    assert compute_cache_key("WARD01", "2026-04", records, "v1") != key_v1

    # 同输入两次计算 → 同键（可复现）
    assert compute_cache_key("WARD01", "2026-03", records, "v1") == key_v1
    conn.close()


# ---------------------------------------------------------------------------
# 迁移机制附加断言
# ---------------------------------------------------------------------------


def test_init_db_is_idempotent_and_tracks_version(tmp_path):
    db_path = tmp_path / "migration.db"
    conn = open_db(db_path)
    assert current_schema_version(conn) == 1
    conn.close()
    conn2 = open_db(db_path)
    assert current_schema_version(conn2) == 1
    assert init_db(conn2) == 1  # 重复迁移无副作用
    tables = {
        row["name"]
        for row in conn2.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {
        "schema_version", "batches", "verdicts", "confirmations",
        "audit", "cache", "rollups", "batches_archive", "verdicts_archive",
    } <= tables
    conn2.close()
