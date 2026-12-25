"""运维通道：``python -m core_system_check.cli``。

日常场景走桌面窗口，本 CLI 是**排障与批量核对**通道：

* ``check`` —— 跑一个批次：取数 → **五节点判定流水线**（任务 8 落地后走
  ``engine/pipeline.run_records``，过渡性的「算子未实现条款跳过」机制已移除）
  → 落《本批核查底稿》与错误清单
* ``export`` —— 跑判定（或从库读 ``--batch-ref``）并导出《本批核查底稿》
  xlsx + csv（任务 12）；判定行同步登记进状态库，供 ``stats`` 消费
* ``stats`` —— 从状态库读判定行跑四类条款级统计并打印摘要（任务 42）
* ``doctor`` —— 绑定完整性自检 + 条款目录摘要 + 凭据位配置（只报存在，不打印值）
* ``replay`` —— 重放待写回队列（pending_writeback 批次重新写回，成功清标记）
* ``recheck`` —— 按新规则集版本重跑历史批次并比对结论（口径变更告警）

一条命令复现全部结论：同样的输入重复执行，产物逐字节一致。

语义通道未配置时：CS-R14 全部待人工并打印降级说明（spec §9「降级批」口径 ——
不产出任何自动结论；模型结论的确认闸在写回层，不在本通道）。
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys
from typing import Optional, Sequence

from core_system_check.adapters.base import DutySlot, ExecutionRecord, RowError
from core_system_check.adapters.file_drop import default_roster_for, read_duty_slots, read_records
from core_system_check.clauses.binding import SUPPORTED_OPERATORS, validate_binding
from core_system_check.clauses.catalog import load_catalog
from core_system_check.engine.gold_bridge import ConversionRejection
from core_system_check.engine.operators import OPERATORS
from core_system_check.engine.pipeline import run_records
from core_system_check.engine.statistics import load_batches_from_repo, compute_statistics
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    compliance_by_clause,
    VerdictRow,
)
from core_system_check.errors import IngestError
from core_system_check.reporting.export import (
    VERDICT_COLUMNS_EXT,
    write_errors_csv,
    write_verdicts_csv_ext,
    write_workbook_csv,
    write_workbook_xlsx,
)
from core_system_check.store.repo import BatchRepository, ConfirmationRepository, VerdictRepository
from core_system_check.store.db import open_db

DEFAULT_RULE_SET = "v1"
DEFAULT_OUT_DIR = pathlib.Path("out")
#: 状态库缺省路径（export 落库 / stats 读库共用；``--db`` 可覆盖）。
DEFAULT_STORE_DB = DEFAULT_OUT_DIR / "check_state.db"

#: 底稿列常量收敛在 ``reporting/export.py``（任务 12）；这里再导出供旧引用方使用。
__all__ = ["main", "build_parser", "VERDICT_COLUMNS_EXT"]

#: doctor 自检要报告的凭据位（只报**是否存在**，绝不打印值）。
CREDENTIAL_ENV_VARS = (
    "EMR_API_TOKEN",
    "HIS_DB_DSN",
    "HIS_DB_PASSWORD",
    "QC_API_TOKEN",
    "MODEL_BASE_URL",
)


def _period_of(records: Sequence[ExecutionRecord], slots: Sequence[DutySlot]) -> str:
    """批次期间展示值：取首条记录 / 排班的年月（形态 ``YYYY-MM``）。"""
    for record in records:
        return record.occurred_at.strftime("%Y-%m")
    for slot in slots:
        return slot.day.strftime("%Y-%m")
    return ""


def _ward_of(records: Sequence[ExecutionRecord], slots: Sequence[DutySlot]) -> str:
    for record in records:
        if record.ward_code:
            return record.ward_code
    for slot in slots:
        if slot.ward_code:
            return slot.ward_code
    return ""


def cmd_check(args: argparse.Namespace) -> int:
    catalog = load_catalog(args.catalog, rule_set=args.rule_set)
    sample_path = pathlib.Path(args.sample)
    parsed = read_records(sample_path)

    errors: list[RowError] = list(parsed.errors)
    slots: list[DutySlot] = []
    roster_path = pathlib.Path(args.roster) if args.roster else default_roster_for(sample_path)
    if roster_path is not None and roster_path.exists():
        roster_slots, roster_errors, _encoding = read_duty_slots(roster_path)
        slots.extend(roster_slots)
        errors.extend(roster_errors)
    else:
        print(
            f"[警告] 未找到排班表（{roster_path}），工作日口径无法确定，相关判定将标「待人工」",
            file=sys.stderr,
        )

    # 记录类型缺失的记录无法归类到任何判定条款 —— 与金标准转换同一纪律：
    # 拒判进清单（E_RECORD_UNATTRIBUTABLE），不按正文关键词猜，也不静默丢弃。
    records: list[ExecutionRecord] = []
    record_rejects: list[ConversionRejection] = []
    for record in parsed.records:
        if not (record.record_type or "").strip():
            record_rejects.append(
                ConversionRejection(
                    raw={
                        "record_id": record.record_id,
                        "ward_code": record.ward_code,
                        "staff_id": record.staff_id,
                        "staff_name": record.staff_name,
                        "text": record.text,
                    },
                    reason_code="E_RECORD_UNATTRIBUTABLE",
                    detail="记录类型为空且无法回填，无法归类判定条款",
                    source_line=record.source_line,
                    record_id=record.record_id,
                )
            )
            continue
        records.append(record)

    result = run_records(
        records,
        slots,
        operations=(),
        catalog=catalog,
        ward_code=_ward_of(records, slots),
        period=_period_of(records, slots),
        source_file=str(sample_path),
        record_rejects=record_rejects,
    )
    rows = result.verdict_rows
    rates = result.compliance

    out_dir = pathlib.Path(args.out_dir)
    verdicts_path = write_verdicts_csv_ext(out_dir / "verdicts.csv", rows, rates)
    errors_path = write_errors_csv(out_dir / "parse_errors.csv", errors)

    print(f"来源文件：{sample_path}（{parsed.encoding}）")
    print(
        f"读取行数：{parsed.total_lines}｜可用记录：{len(records)}｜解析失败：{len(errors) + len(record_rejects)} 行"
    )
    print(f"条款数：{len(catalog.clauses)}｜判定行数：{len(rows)}｜规则集版本：{result.rule_set_version}")
    cal_reg = result.calendar_registration
    if cal_reg.get("registered"):
        print(f"工作日历：{', '.join(str(y) for y in cal_reg.get('covered_years', []))} 年度口径已登记（来源见底稿）")
    else:
        print("工作日历：口径未登记（相关判定按纪律标「口径未登记」，不按默认工作日处理）")
    for code, stat in sorted(rates.items()):
        exempt_cell = f"／本期豁免 {stat.get(VERDICT_EXEMPT, 0)}" if stat.get(VERDICT_EXEMPT, 0) else ""
        print(
            f"  {code or '（拒判）'}：达标 {stat.get(VERDICT_PASS, 0)}／不达标 {stat.get(VERDICT_FAIL, 0)}"
            f"／待人工 {stat.get(VERDICT_PENDING, 0)}{exempt_cell}"
            f"｜达成率 {stat.get('rate', 0.0):.0%}（分母只计已判定 {stat.get('decided', 0)} 条）"
        )
    if result.degraded:
        for note in result.degradation_notes:
            print(f"[降级] {note}")
        print(
            "[降级] 处置：配置 MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME 后重跑；"
            "降级期间 CS-R01–R13 照常出结论（部分降级批）"
        )
    if result.conflicts:
        print(f"口径冲突 {len(result.conflicts)} 条（拒判进冲突清单，不择一）：")
        for conflict in result.conflicts:
            print(f"  {conflict.describe()}")
    reject_rows = [row for row in rows if not row.clause_code]
    if reject_rows:
        print(f"拒判行 {len(reject_rows)} 条（待人工，见底稿原因码）")
    print(f"底稿：{verdicts_path}")
    print(f"错误清单：{errors_path}")
    if errors:
        print("解析失败行（逐行带行号，未丢弃）：")
        for error in errors:
            print(f"  第 {error.line_no} 行 [{error.code}] {error.detail}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """绑定完整性自检 + 条款目录摘要 + 凭据位配置（只报存在，不打印值）。

    自检错误时退出码非 0，不得静默跳过。
    """
    try:
        catalog = load_catalog(args.catalog, rule_set=args.rule_set)
    except IngestError as exc:
        print(f"[错误] {exc.code} {exc}", file=sys.stderr)
        print(f"[处置] {exc.action}", file=sys.stderr)
        return 2

    report = validate_binding(catalog)

    print("=== ① 绑定自检结论 ===")
    verdict = "通过" if report.ok else "不通过"
    print(
        f"结论：{verdict}｜错误 {len(report.errors)}｜警告 {len(report.warnings)}"
        f"｜提示 {len(report.notices)}"
    )
    for item in report.errors:
        print(f"  [错误] {item.message}")
    for item in report.warnings:
        print(f"  [警告] {item.message}")
    for item in report.notices:
        print(f"  [提示] {item.message}")
    orphans = report.orphans()
    print(f"孤儿算子：{'、'.join(item.operator for item in orphans) if orphans else '无'}")

    print("=== ② 条款目录摘要 ===")
    print(f"条款数：{len(catalog.clauses)}")
    distribution: dict[str, int] = {}
    for clause in catalog.clauses:
        distribution[clause.operator] = distribution.get(clause.operator, 0) + 1
    implemented = set(OPERATORS.keys())
    print("算子分布（契约声明顺序）：")
    for operator in SUPPORTED_OPERATORS:
        state = "已实现" if operator in implemented else "待实现"
        print(f"  {operator}：{distribution.get(operator, 0)} 条（{state}）")
    implemented_ops = [op for op in SUPPORTED_OPERATORS if op in implemented]
    pending_ops = [op for op in SUPPORTED_OPERATORS if op not in implemented]
    print(f"已实现算子：{'、'.join(implemented_ops) if implemented_ops else '无'}")
    print(f"待实现算子：{'、'.join(pending_ops) if pending_ops else '无'}")

    print("=== ③ 凭据位配置（只报是否存在，绝不打印值） ===")
    for var in CREDENTIAL_ENV_VARS:
        print(f"  {var}：{'已配置' if os.environ.get(var) else '未配置'}")

    return 0 if report.ok else 2


def _load_batch(
    sample: str,
    roster: Optional[str],
    rule_set: str,
    catalog_path: Optional[str],
):
    """export 子命令用：取数 → 五节点判定流水线（与 check 同一纪律）。

    返回 ``(catalog, parsed, records, record_rejects, slots, errors, result)``；
    排班表缺失时打印警告（工作日口径无法确定，相关判定标「待人工」）。
    ``cmd_check`` 保持原实现不动（竖切片红线：行为与产物逐字节不变）。
    """
    catalog = load_catalog(catalog_path, rule_set=rule_set)
    sample_path = pathlib.Path(sample)
    parsed = read_records(sample_path)

    errors: list[RowError] = list(parsed.errors)
    slots: list[DutySlot] = []
    roster_path = pathlib.Path(roster) if roster else default_roster_for(sample_path)
    if roster_path is not None and roster_path.exists():
        roster_slots, roster_errors, _encoding = read_duty_slots(roster_path)
        slots.extend(roster_slots)
        errors.extend(roster_errors)
    else:
        print(
            f"[警告] 未找到排班表（{roster_path}），工作日口径无法确定，相关判定将标「待人工」",
            file=sys.stderr,
        )

    records: list[ExecutionRecord] = []
    record_rejects: list[ConversionRejection] = []
    for record in parsed.records:
        if not (record.record_type or "").strip():
            record_rejects.append(
                ConversionRejection(
                    raw={
                        "record_id": record.record_id,
                        "ward_code": record.ward_code,
                        "staff_id": record.staff_id,
                        "staff_name": record.staff_name,
                        "text": record.text,
                    },
                    reason_code="E_RECORD_UNATTRIBUTABLE",
                    detail="记录类型为空且无法回填，无法归类判定条款",
                    source_line=record.source_line,
                    record_id=record.record_id,
                )
            )
            continue
        records.append(record)

    result = run_records(
        records,
        slots,
        operations=(),
        catalog=catalog,
        ward_code=_ward_of(records, slots),
        period=_period_of(records, slots),
        source_file=str(sample_path),
        record_rejects=record_rejects,
    )
    return catalog, parsed, records, record_rejects, slots, errors, result


def cmd_export(args: argparse.Namespace) -> int:
    """导出《本批核查底稿》xlsx + csv（任务 12）。

    * ``--sample``：跑判定后导出，判定行同步登记进状态库（``--db``）供 stats 消费；
    * ``--batch-ref``：不跑判定，直接从状态库读该批次判定行导出。

    豁免行独立分区（xlsx 单独 sheet「本期豁免」；csv 分区注释行），不计入达成率
    分子；导出为脱敏后数据（住院号掩码为「脱敏样例-末4位」）。
    """
    out_dir = pathlib.Path(args.out_dir)
    db_path = pathlib.Path(args.db)

    if args.batch_ref:
        conn = open_db(db_path)
        try:
            batch = BatchRepository(conn).get(args.batch_ref)
            if batch is None:
                print(f"[错误] 状态库中无批次 {args.batch_ref}（{db_path}）", file=sys.stderr)
                return 2
            rows = VerdictRepository(conn).list_for_batch(args.batch_ref)
            confirmations = {
                (rec.clause_code, rec.ward_code, rec.staff_id, rec.day): (
                    rec.confirmed_by,
                    rec.confirmed_at,
                )
                for rec in ConfirmationRepository(conn).list_for_batch(args.batch_ref)
            }
        finally:
            conn.close()
        inpatient_by_record: dict[str, str] = {}
        rates = compliance_by_clause(rows)
    else:
        if not args.sample:
            print("[错误] export 需要 --sample 或 --batch-ref 之一", file=sys.stderr)
            return 2
        catalog, parsed, records, record_rejects, slots, errors, result = _load_batch(
            args.sample, args.roster, args.rule_set, args.catalog
        )
        rows = result.verdict_rows
        rates = result.compliance
        confirmations = {}
        inpatient_by_record = {
            record.record_id: record.inpatient_no for record in parsed.records
        }
        # 判定行登记进状态库（批次级整批替换；**不推进批次状态**——状态只由确认动作推进）
        conn = open_db(db_path)
        try:
            batch = BatchRepository(conn).get_or_create(
                _ward_of(records, slots), _period_of(records, slots), result.rule_set_version
            )
            VerdictRepository(conn).replace_for_batch(batch.batch_ref, rows)
            conn.commit()
            batch_ref = batch.batch_ref
        finally:
            conn.close()
        print(f"状态库：{db_path}（批次 {batch_ref[:12]}… 已登记 {len(rows)} 行判定）")

    csv_result = write_workbook_csv(
        out_dir / "核查底稿.csv",
        rows,
        rates,
        confirmations=confirmations,
        inpatient_by_record=inpatient_by_record,
    )
    xlsx_result = write_workbook_xlsx(
        out_dir / "核查底稿.xlsx",
        rows,
        rates,
        confirmations=confirmations,
        inpatient_by_record=inpatient_by_record,
    )
    print(
        f"底稿 csv：{csv_result.path}"
        f"（正常 {csv_result.normal_rows} 行 + 豁免分区 {csv_result.exempt_rows} 行）"
    )
    exempt_cell = (
        f" + sheet「本期豁免」{xlsx_result.exempt_rows} 行" if xlsx_result.exempt_rows else ""
    )
    print(
        f"底稿 xlsx：{xlsx_result.path}"
        f"（sheet「核查底稿」{xlsx_result.normal_rows} 行{exempt_cell}）"
    )
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    """从状态库读判定行跑四类条款级统计并打印摘要（任务 42）。"""
    db_path = pathlib.Path(args.db)
    if not db_path.exists():
        print(f"状态库不存在：{db_path}（先跑 export --sample 落库）", file=sys.stderr)
        return 0
    conn = open_db(db_path)
    try:
        slices = load_batches_from_repo(conn, rule_set=args.rule_set, period=args.period)
    finally:
        conn.close()

    known_codes: tuple[str, ...] = ()
    try:
        known_codes = load_catalog(args.catalog, rule_set=args.rule_set or DEFAULT_RULE_SET).codes
    except IngestError as exc:
        print(f"[警告] 条款目录装载失败，空白清单跳过：{exc}", file=sys.stderr)

    result = compute_statistics(slices, all_clause_codes=known_codes)

    print("=== 条款级统计（M-F） ===")
    if not slices:
        print("库内无匹配批次（--rule-set / --period 过滤后为空），无统计产出。")
        print(f"分母口径说明：{result.denominator_note}")
        return 0
    print(
        f"批次范围：{len(slices)} 批｜判定行 {result.total_rows} 行｜"
        f"病区 {len({b.ward_code for b in slices})} 个｜期间 {len({b.period for b in slices})} 个"
    )
    if not result.comparable:
        print(f"[口径不可比] {result.reason}")
        print("比较类结果（排行 / 最薄弱 / 连续不达标）已拒绝产出。")
    else:
        print("① 条款级达成率排行（最常被违反在前）：")
        for row in result.ranking:
            exempt_cell = f"／本期豁免 {row.exempt_count}" if row.exempt_count else ""
            print(
                f"  {row.clause_code}：不达标 {row.fail_count}／达标 {row.pass_count}"
                f"／待人工 {row.pending_count}{exempt_cell}"
                f"｜达成率 {row.rate:.0%}（分母只计已判定 {row.decided} 条）"
            )
        if result.weakest:
            print(
                f"② 最薄弱条款：{result.weakest.clause_code}"
                f"（达成率 {result.weakest.rate:.0%}，分母 {result.weakest.decided} 条）"
            )
        else:
            print("② 最薄弱条款：无（库内无已判定条款）")
        print(f"③ 连续不达标科室（≥2 期）：{len(result.consecutive_fails)} 条")
        for row in result.consecutive_fails:
            print(
                f"  {row.ward_code} · {row.clause_code}："
                f"连续 {row.streak} 期（{'、'.join(row.periods)}）"
            )
    print(f"④ 条款空白清单（零覆盖 {len(result.blank_clauses)} 条）：")
    if result.blank_clauses:
        print("  " + "、".join(result.blank_clauses))
    else:
        print("  无（目录条款均被覆盖或未提供目录）")
    print(f"分母口径说明：{result.denominator_note}")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    """失败队列重放：对 ``pending_writeback`` 批次重新走写回（任务 11 的运维出口）。

    成功则清待写回标记；重放时确认已被撤回 / 快照已失效的批次**拒发且保留标记**
    （落审计），其余批次照常重试；单个批次失败不炸整个队列。
    凭据位未配置时如实报 ``E_WRITEBACK_NOT_CONFIGURED``，不发任何请求。
    """
    from core_system_check.reporting.drafts import drafts_as_payload
    from core_system_check.workflow import QcLedgerClient, replay_pending

    conn = open_db(pathlib.Path(args.db))
    try:
        report = replay_pending(
            conn,
            client=QcLedgerClient(),
            draft_provider=drafts_as_payload,
            actor="cli-replay",
        )
    finally:
        conn.close()

    print("=== 待写回队列重放（M-G） ===")
    if report.attempted == 0:
        print("无待写回批次（队列空）。")
        return 0
    print(
        f"尝试 {report.attempted} 批｜成功 {report.succeeded}"
        f"｜仍待写回 {report.still_pending}｜拒发 {report.rejected}"
    )
    for detail in report.details:
        ref = str(detail.get("batch_ref", ""))[:12]
        ok = detail.get("ok")
        code = detail.get("error_code", "")
        note = detail.get("detail", "")
        print(f"  批次 {ref}…：{'成功' if ok else '未决'} {code} {note}".rstrip())
    return 0


def cmd_recheck(args: argparse.Namespace) -> int:
    """按（新）规则集版本重跑历史批次并比对结论（任务 19「口径已变更，需重跑」的运维出口）。

    * ``--batch-ref``：从状态库读历史判定行；``--sample`` / ``--roster`` 给出原始数据源；
    * 以 ``--rule-set`` 重跑五节点判定流水线；
    * 输出：旧 / 新版本、判定行数与结论变化清单（最多 ``--show`` 行）；
    * 口径变更告警：版本与历史批次不一致 → 幂等键随之变化，台账侧视作新批次。
    """
    from core_system_check.clauses.version import rerun_alerts

    if not args.batch_ref:
        print("[错误] recheck 需要 --batch-ref（状态库批次引用）", file=sys.stderr)
        return 2
    if not args.sample:
        print("[错误] recheck 需要 --sample（原始数据源文件）", file=sys.stderr)
        return 2

    conn = open_db(pathlib.Path(args.db))
    try:
        batch = BatchRepository(conn).get(args.batch_ref)
        if batch is None:
            print(f"[错误] 状态库中无批次 {args.batch_ref}", file=sys.stderr)
            return 2
        old_rows = VerdictRepository(conn).list_for_batch(args.batch_ref)
        old_version = batch.rule_set_version
    finally:
        conn.close()

    _catalog, _parsed, records, _rejects, slots, _errors, result = _load_batch(
        args.sample, args.roster, args.rule_set, args.catalog
    )
    new_rows = result.verdict_rows
    new_version = result.rule_set_version

    def _key(row: VerdictRow) -> tuple:
        day = "" if row.day is None else row.day.isoformat()
        return (row.clause_code, row.ward_code, row.staff_id, day, row.subject_id)

    old_by_key = {_key(row): row for row in old_rows}
    new_by_key = {_key(row): row for row in new_rows}
    changed = [
        (key, old_by_key[key].verdict, new_by_key[key].verdict)
        for key in old_by_key.keys() & new_by_key.keys()
        if old_by_key[key].verdict != new_by_key[key].verdict
    ]
    only_old = sorted(old_by_key.keys() - new_by_key.keys())
    only_new = sorted(new_by_key.keys() - old_by_key.keys())

    print("=== 历史批次重跑比对（M-A 口径版本化） ===")
    print(f"批次：{args.batch_ref[:12]}…｜旧版本：{old_version}｜新版本：{new_version}")
    print(
        f"判定行：旧 {len(old_rows)} → 新 {len(new_rows)}"
        f"｜结论变化 {len(changed)} 条｜仅旧有 {len(only_old)}｜仅新有 {len(only_new)}"
    )
    for key, old_verdict, new_verdict in changed[: args.show]:
        print(f"  {key[0] or '（拒判）'} {key[1]}/{key[2]}/{key[3]}：{old_verdict} → {new_verdict}")
    if len(changed) > args.show:
        print(f"  …其余 {len(changed) - args.show} 条结论变化省略（--show 调整）")

    for alert in rerun_alerts(new_version, [batch]):
        print(f"[告警] {alert.message}")
    if new_version == old_version:
        print("口径版本未变化：重跑结论与历史批次同口径可比。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m core_system_check.cli",
        description="核心制度执行核查系统 · 运维通道",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="跑一个批次并导出核查底稿")
    check.add_argument("--sample", required=True, help="病区执行记录导出文件（csv / xlsx）")
    check.add_argument("--roster", default=None, help="排班表路径（缺省取样例同目录 ward_duty_roster.csv）")
    check.add_argument("--rule-set", default=DEFAULT_RULE_SET, help="规则集版本")
    check.add_argument("--catalog", default=None, help="条款目录路径（缺省用内置 catalog.yaml）")
    check.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="产物目录")
    check.set_defaults(func=cmd_check)

    export = sub.add_parser("export", help="导出《本批核查底稿》xlsx + csv（任务 12）")
    export.add_argument("--sample", default=None, help="病区执行记录导出文件（与 --batch-ref 二选一）")
    export.add_argument("--roster", default=None, help="排班表路径（缺省取样例同目录 ward_duty_roster.csv）")
    export.add_argument("--batch-ref", default=None, help="状态库批次引用（缺省跑 --sample 判定）")
    export.add_argument("--rule-set", default=DEFAULT_RULE_SET, help="规则集版本")
    export.add_argument("--catalog", default=None, help="条款目录路径（缺省用内置 catalog.yaml）")
    export.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="产物目录")
    export.add_argument("--db", default=str(DEFAULT_STORE_DB), help="状态库路径（判定行落库 / 读取）")
    export.set_defaults(func=cmd_export)

    stats = sub.add_parser("stats", help="条款级统计：排行 / 最薄弱 / 连续不达标 / 空白清单（任务 42）")
    stats.add_argument("--db", default=str(DEFAULT_STORE_DB), help="状态库路径")
    stats.add_argument("--rule-set", default=None, help="只统计该规则集版本的批次")
    stats.add_argument("--period", default=None, help="只统计该期间（YYYY-MM）的批次")
    stats.add_argument("--catalog", default=None, help="条款目录路径（空白清单用）")
    stats.set_defaults(func=cmd_stats)

    doctor = sub.add_parser("doctor", help="绑定完整性自检 + 条款目录摘要 + 凭据位配置")
    doctor.add_argument("--rule-set", default=DEFAULT_RULE_SET, help="规则集版本")
    doctor.add_argument("--catalog", default=None, help="条款目录路径（缺省用内置 catalog.yaml）")
    doctor.set_defaults(func=cmd_doctor)

    replay = sub.add_parser("replay", help="重放待写回队列（pending_writeback 批次重新写回）")
    replay.add_argument("--db", default=str(DEFAULT_STORE_DB), help="状态库路径")
    replay.set_defaults(func=cmd_replay)

    recheck = sub.add_parser("recheck", help="按新规则集版本重跑历史批次并比对结论")
    recheck.add_argument("--batch-ref", required=True, help="状态库批次引用")
    recheck.add_argument("--sample", required=True, help="原始数据源文件（与首跑同一份）")
    recheck.add_argument("--roster", default=None, help="排班表路径（缺省取样例同目录 ward_duty_roster.csv）")
    recheck.add_argument("--rule-set", default=DEFAULT_RULE_SET, help="规则集版本（可比对新旧口径）")
    recheck.add_argument("--catalog", default=None, help="条款目录路径（缺省用内置 catalog.yaml）")
    recheck.add_argument("--db", default=str(DEFAULT_STORE_DB), help="状态库路径")
    recheck.add_argument("--show", type=int, default=10, help="结论变化清单最多打印行数")
    recheck.set_defaults(func=cmd_recheck)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except IngestError as exc:
        print(f"[错误] {exc.code} {exc}", file=sys.stderr)
        print(f"[处置] {exc.action}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
