"""五节点判定流水线（任务 8 · M-C 判定内核）。

**解析 → 实体绑定 → 规则 → 语义 → 汇总** —— 节点间传结构化上下文
（:class:`PipelineContext`），每条判定行带 :attr:`~core_system_check.engine.verdicts.VerdictRow.decision_path`
（经过的节点序列 + operator_params 承载各节点参数），与金标准对拍可核对：

* **不可判定记在发生该判断的节点上**：解析节点绑不上的记录（缺病区 / 缺类型 /
  缺时间 / 口径冲突）→ decision_path 止于「解析」；实体绑定节点冲突（同名多工号 /
  跨科室代管）→ 止于「实体绑定」；规则节点正常出结论 → 「解析 → 实体绑定 → 规则」；
  语义节点（CS-R14）→ 「解析 → 实体绑定 → 语义」。
* **短路与续跑**：实体冲突 / 口径冲突的记录**不再进规则节点**，直接产出拒判行
  （待人工 + 冲突 reason_code）；**语义节点不可达**（未注入语义判定器）时**续跑至
  汇总节点**并打降级标记（``degraded=True`` + CS-R14 全待人工，与 spec §9 语义通道
  降级口径一致）。语义判定器经**依赖注入**（``semantic_judge: Callable | None``），
  本模块**不 import semantics/** —— 语义通道由并行代理实现。
* **公共入口**：:func:`run_case` 直接喂金标准 ``input`` 形态（任务 9 对拍复用）；
  :func:`run_records` 供 CLI / 界面消费内部结构。

跨源合并（engine/merge.py）在解析节点内执行：同 record_id 内容一致 → 去重计次；
不一致 → 口径冲突（E_SOURCE_CONFLICT）拒判。两路（接口 / 文件）的合并由调用方先经
:func:`~core_system_check.engine.merge.merge_sources` 完成后把干净记录交给本流水线。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Iterable, Optional, Sequence

from core_system_check.adapters.base import DutySlot, ExecutionRecord, OperationEvent
from core_system_check.adapters.binding import (
    SynonymTable,
)
from core_system_check.adapters.capability import DegradationResult
from core_system_check.clauses.catalog import Catalog, Clause, load_catalog
from core_system_check.clauses.selectors import Exemption, validate_exemption
from core_system_check.clauses.version import compute_rule_set_version
from core_system_check.engine import merge as merge_mod
from core_system_check.engine.calendar import EngineCalendar, calendar_years_for
from core_system_check.engine.gold_bridge import (
    ConversionRejection,
    convert_case_input,
)
from core_system_check.engine.merge import (
    MergeResult,
    RecordConflict,
    detect_cross_ward_proxy,
    flag_duplicate_record_ids,
)
from core_system_check.engine.operators import (
    NODE_ENTITY,
    NODE_INGEST,
    NODE_RULE,
    NODE_SEMANTIC,
    NODE_SUMMARY,
    LEVEL_MAPPING_VERSION,
    OperatorContext,
    OperatorResult,
    run_operator,
)
from core_system_check.engine.reasons import (  # noqa: F401  （导入即登记引擎自有原因码）
    E_CROSS_WARD_PROXY,
    E_SEMANTIC_UNAVAILABLE,
    E_SOURCE_CONFLICT,
)
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_PASS,
    VERDICT_PENDING,
    VerdictRow,
    compliance_by_clause,
)
from core_system_check.errors import IngestError

#: 语义判定器协议：``judge(clause, record, context) -> {verdict, reason_code?, evidence_span?, confidence?}``
SemanticJudge = Callable[[Clause, ExecutionRecord, OperatorContext], Any]


# ---------------------------------------------------------------------------
# 上下文与产物
# ---------------------------------------------------------------------------


@dataclass
class RejectEntry:
    """一条拒判条目（解析 / 实体绑定 / 口径冲突 / 跨科室代管）。"""

    node: str
    reason_code: str
    detail: str
    record_id: str = ""
    ward_code: str = ""
    staff_id: str = ""
    staff_name: str = ""
    day: Optional[date] = None
    source_file: str = ""
    source_line: int = 0
    text: str = ""

    def as_dict(self) -> dict:
        return {
            "node": self.node,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "record_id": self.record_id,
            "ward_code": self.ward_code,
            "staff_id": self.staff_id,
            "staff_name": self.staff_name,
            "day": self.day.isoformat() if self.day else "",
            "source_file": self.source_file,
            "source_line": self.source_line,
            "text": self.text[:120],
        }


@dataclass
class PipelineContext:
    """节点间传递的结构化上下文（任务 8 步骤 1）。"""

    catalog: Catalog
    ward_code: str = ""
    period: str = ""
    #: 解析节点产物：干净记录（已合并 / 去重；冲突记录已被拒判）。
    records: list[ExecutionRecord] = field(default_factory=list)
    duty_slots: list[DutySlot] = field(default_factory=list)
    operations: list[OperationEvent] = field(default_factory=list)
    #: 合并结果（同来源去重 / 口径冲突）。
    merge_result: Optional[MergeResult] = None
    #: 实体绑定节点产物。
    bound_staff_ids: frozenset[str] = frozenset()
    known_staff_ids: frozenset[str] = frozenset()
    unbound_record_ids: frozenset[str] = frozenset()
    #: 解析节点短路的口径冲突组（(病区, 医师, 日)）与冲突证据 —— 传导给频次/周算子。
    conflict_groups: frozenset = frozenset()
    conflict_evidence: dict = field(default_factory=dict)
    #: 能力降级清单（取数层注入时消费）。
    degradation: Optional[DegradationResult] = None
    #: 工作日历（口径标记 / 交叉核对）。
    calendar: Optional[EngineCalendar] = None
    synonym_table: Optional[SynonymTable] = None
    rule_set_version: str = ""
    level_mapping_version: str = LEVEL_MAPPING_VERSION
    #: 生效批次豁免（selectors 校验通过）与被拒的豁免申请。
    exemptions: tuple[Exemption, ...] = ()
    exemption_rejections: tuple[tuple[str, str], ...] = ()
    #: 语义判定器（None = 不可达 → 降级续跑）。
    semantic_judge: Optional[SemanticJudge] = None
    #: 语义节点的判定结果（记录编号 → 结论），供汇总留痕。
    semantic_results: dict[str, str] = field(default_factory=dict)
    source_file: str = ""


@dataclass
class PipelineResult:
    """一次流水线执行的完整产物。"""

    verdict_rows: list[VerdictRow] = field(default_factory=list)
    #: 口径冲突清单（E_SOURCE_CONFLICT，拒判不择一）。
    conflicts: list[RecordConflict] = field(default_factory=list)
    #: 全部拒判条目（解析 + 实体绑定 + 跨科室代管 + 口径冲突 + 排班/手术拒收）。
    rejections: list[RejectEntry] = field(default_factory=list)
    #: 语义通道降级标记（spec §9「降级批」）。
    degraded: bool = False
    degradation_notes: list[str] = field(default_factory=list)
    #: 终到节点分布：{节点: 判定行数}。
    decision_path_summary: dict[str, int] = field(default_factory=dict)
    #: 条款级达成率（分母只计已判定；待人工与本期豁免单列）。
    compliance: dict[str, dict] = field(default_factory=dict)
    rule_set_version: str = ""
    calendar_registration: dict = field(default_factory=dict)
    context: Optional[PipelineContext] = None
    #: case_input 转换产物（run_case 路径才有；任务 9 对拍回指用）。
    case_conversion: Any = None

    @property
    def decided_rows(self) -> list[VerdictRow]:
        return [row for row in self.verdict_rows if row.verdict in (VERDICT_PASS, "不达标")]

    def rows_for_clause(self, clause_code: str) -> list[VerdictRow]:
        return [row for row in self.verdict_rows if row.clause_code == clause_code]

    def summary(self) -> dict:
        counts = {VERDICT_PASS: 0, "不达标": 0, VERDICT_PENDING: 0, VERDICT_EXEMPT: 0}
        for row in self.verdict_rows:
            if row.verdict in counts:
                counts[row.verdict] += 1
        return {
            "rule_set_version": self.rule_set_version,
            "rows": len(self.verdict_rows),
            "达标": counts[VERDICT_PASS],
            "不达标": counts["不达标"],
            "待人工": counts[VERDICT_PENDING],
            "本期豁免": counts[VERDICT_EXEMPT],
            "degraded": self.degraded,
            "degradation_notes": list(self.degradation_notes),
            "conflicts": len(self.conflicts),
            "rejections": len(self.rejections),
            "decision_path_summary": dict(self.decision_path_summary),
            "compliance": {code: dict(stat) for code, stat in self.compliance.items()},
        }


# ---------------------------------------------------------------------------
# 节点 1：解析（转换 → 合并 / 去重 / 口径冲突）
# ---------------------------------------------------------------------------


def node_parse(ctx: PipelineContext, record_rejects: Sequence[ConversionRejection] = ()) -> list[RejectEntry]:
    """解析节点：合并同 record_id 记录、隔离口径冲突、登记转换拒判。

    返回本节点产生的拒判条目（口径冲突 + 转换拒判）；冲突记录不进后续节点。
    """
    rejects: list[RejectEntry] = []
    for rejection in record_rejects:
        raw = rejection.raw or {}
        rejects.append(
            RejectEntry(
                node=NODE_INGEST,
                reason_code=rejection.reason_code,
                detail=rejection.detail,
                record_id=str(raw.get("record_id") or "").strip(),
                ward_code=str(raw.get("ward_code") or "").strip(),
                staff_id=str(raw.get("staff_id") or "").strip(),
                staff_name=str(raw.get("staff_name") or "").strip(),
                day=None,
                source_file=ctx.source_file,
                source_line=rejection.source_line,
                text=str(raw.get("text") or ""),
            )
        )

    clean, conflicts, _deduped = flag_duplicate_record_ids(ctx.records)
    ctx.merge_result = MergeResult(
        merged=[],
        conflicts=conflicts,
        deduped=_deduped,
    )
    ctx.records = clean
    # 冲突组传导信息：冲突记录虽被短路，但其所属 (病区, 医师, 日) 的次数
    # 「说法不一致」，频次/周算子对该组判待人工而不是按 0 次判不达标。
    from core_system_check.engine.verdicts import EvidenceRef

    conflict_groups: set = set()
    conflict_evidence: dict = {}
    for conflict in conflicts:
        record = conflict.left_record
        if record is not None:
            key = (record.ward_code, record.staff_id, record.day)
            conflict_groups.add(key)
            evidence_ref = EvidenceRef(
                record.source_file, record.source_line, record.text, record.record_id
            )
            conflict_evidence.setdefault(key, [])
            conflict_evidence[key].append(evidence_ref)
        rejects.append(
            RejectEntry(
                node=NODE_INGEST,
                reason_code=E_SOURCE_CONFLICT,
                detail=conflict.detail + "：" + "；".join(item.describe() for item in conflict.conflicts),
                record_id=conflict.record_id,
                ward_code=record.ward_code if record else "",
                staff_id=record.staff_id if record else "",
                staff_name=record.staff_name if record else "",
                day=record.day if record else None,
                source_file=record.source_file if record else ctx.source_file,
                source_line=record.source_line if record else 0,
                text=record.text if record else "",
            )
        )
    ctx.conflict_groups = frozenset(conflict_groups)
    ctx.conflict_evidence = {key: tuple(refs) for key, refs in conflict_evidence.items()}
    return rejects


# ---------------------------------------------------------------------------
# 节点 2：实体绑定（归一 → 冲突拒判 → 跨科室代管检测）
# ---------------------------------------------------------------------------


def _load_default_synonym_table() -> SynonymTable:
    """装载产品登记的同义词表；缺文件不炸批次（降级为仅排班台账绑定）。"""
    from core_system_check.adapters.binding import DEFAULT_SYNONYM_PATH

    try:
        return SynonymTable.from_yaml(DEFAULT_SYNONYM_PATH)
    except (IngestError, OSError, ValueError):
        return SynonymTable([])


def node_bind(ctx: PipelineContext) -> list[RejectEntry]:
    """实体绑定节点：姓名 / 职称 / 工号归一到 staff_id；冲突拒判，绝不择一。

    绑定依据两层：① 本批排班台账（权威：工号 ↔ 姓名 ↔ 病区）；② 同义词表
    （人工登记）。绑不上的记录 **passthrough**（带 unbound 标记）交给规则节点 ——
    频次类条款会按「无排班 → E_ROSTER_MISSING 待人工」兜住（金标准 S1-016）；
    但**有正面冲突证据**（同名不同工号 / 工号登记在其他病区）的一律拒判。
    """

    rejects: list[RejectEntry] = []
    table = ctx.synonym_table if ctx.synonym_table is not None else _load_default_synonym_table()
    ctx.synonym_table = table

    ledger_id_name: dict[str, str] = {}
    ledger_id_ward: dict[str, str] = {}
    ledger_name_ids: dict[str, set[str]] = {}
    for slot in ctx.duty_slots:
        sid = (slot.staff_id or "").strip()
        ledger_id_name.setdefault(sid, slot.staff_name)
        ledger_id_ward.setdefault(sid, slot.ward_code)
        if slot.staff_name:
            ledger_name_ids.setdefault(slot.staff_name.strip(), set()).add(sid)

    bound_ids: set[str] = set()
    unbound_ids: set[str] = set()
    surviving: list[ExecutionRecord] = []

    for record in ctx.records:
        staff_id = (record.staff_id or "").strip()
        name = (record.staff_name or "").strip()

        # ① 工号直接命中排班台账 / 同义词表 → 正向绑定（再做病区一致性核对）。
        if staff_id and staff_id in ledger_id_name:
            slot_ward = ledger_id_ward.get(staff_id, "")
            if slot_ward and slot_ward != record.ward_code:
                rejects.append(_entity_reject(ctx, record, E_CROSS_WARD_PROXY,
                                              f"工号 {staff_id} 登记在病区 {slot_ward}，与本记录病区 {record.ward_code} 不一致（跨科室代管）"))
                continue
            bound_ids.add(staff_id)
            surviving.append(record)
            continue
        if staff_id and table.by_staff_id(staff_id) is not None:
            entry = table.by_staff_id(staff_id)
            if entry is not None and entry.ward_code and entry.ward_code != record.ward_code:
                rejects.append(_entity_reject(ctx, record, E_CROSS_WARD_PROXY,
                                              f"工号 {staff_id} 在同义词表登记于病区 {entry.ward_code}，与本记录病区 {record.ward_code} 不一致（跨科室代管）"))
                continue
            bound_ids.add(staff_id)
            surviving.append(record)
            continue

        # ② 工号查无登记 → 姓名证据核对（同名不同工号 = 实体冲突，拒判不择一）。
        ledger_ids = ledger_name_ids.get(name, set())
        if staff_id and ledger_ids and staff_id not in ledger_ids:
            rejects.append(_entity_reject(ctx, record, "E_ENTITY_CONFLICT",
                                          f"姓名「{name}」在排班台账对应工号 {sorted(ledger_ids)}，与本记录工号 {staff_id} 不一致，拒判不择一"))
            continue
        if staff_id:
            table_candidates = table.by_name(name) if name else []
            table_ids = {e.staff_id for e in table_candidates}
            if len(table_ids) > 1:
                rejects.append(_entity_reject(ctx, record, "E_ENTITY_CONFLICT",
                                              f"姓名「{name}」在同义词表对应多个工号 {sorted(table_ids)}，实体冲突拒判"))
                continue
            if len(table_ids) == 1 and staff_id not in table_ids:
                rejects.append(_entity_reject(ctx, record, "E_ENTITY_CONFLICT",
                                              f"工号 {staff_id} 与姓名「{name}」在同义词表登记的工号不一致，拒判不择一"))
                continue

        # ③ 绑不上 → passthrough（带标记），规则节点按缺排班等口径兜底。
        unbound_ids.add(staff_id or f"name:{name}")
        surviving.append(record)

    # ④ 跨科室代管扫尾：本病区当日无排班且工号登记在别处 → 实体冲突拒判。
    final: list[ExecutionRecord] = []
    for record in surviving:
        proxy = detect_cross_ward_proxy(record, ctx.duty_slots, table)
        if proxy:
            rejects.append(_entity_reject(ctx, record, proxy,
                                          f"记录工号 {record.staff_id} 不在病区 {record.ward_code} 当日排班内，且登记在其他病区（跨科室代管），拒判交质控科认定"))
            continue
        final.append(record)

    ctx.records = final
    ctx.bound_staff_ids = frozenset(bound_ids)
    ctx.known_staff_ids = frozenset(
        set(ledger_id_name)
        | {op.staff_id.strip() for op in ctx.operations if (op.staff_id or "").strip()}
        | {e.staff_id for e in table.entries}
        | bound_ids
    )
    ctx.unbound_record_ids = frozenset(unbound_ids)
    return rejects


def _entity_reject(ctx: PipelineContext, record: ExecutionRecord, reason_code: str, detail: str) -> RejectEntry:
    return RejectEntry(
        node=NODE_ENTITY,
        reason_code=reason_code,
        detail=detail,
        record_id=record.record_id,
        ward_code=record.ward_code,
        staff_id=record.staff_id,
        staff_name=record.staff_name,
        day=record.day,
        source_file=record.source_file,
        source_line=record.source_line,
        text=record.text,
    )


# ---------------------------------------------------------------------------
# 节点 3：规则（算子分发 + 豁免 / 降级转换）
# ---------------------------------------------------------------------------


def node_rule(ctx: PipelineContext) -> list[VerdictRow]:
    """规则节点：逐条款分发算子；批次豁免条款转「本期豁免」；降级条款转待人工。"""
    exempt_codes = {item.clause_code: item.reason for item in ctx.exemptions}
    degraded_codes: set[str] = set()
    if ctx.degradation is not None:
        try:
            degraded_codes = set(ctx.degradation.affected_clauses())
        except AttributeError:  # pragma: no cover - 防御
            degraded_codes = set()

    context = OperatorContext(
        records=ctx.records,
        slots=ctx.duty_slots,
        operations=ctx.operations,
        calendar=ctx.calendar,
        degradation=ctx.degradation,
        bound_staff_ids=ctx.bound_staff_ids,
        known_staff_ids=ctx.known_staff_ids,
        conflict_groups=ctx.conflict_groups,
        conflict_evidence=ctx.conflict_evidence,
        rule_set_version=ctx.rule_set_version,
        level_mapping_version=ctx.level_mapping_version,
        ward_code=ctx.ward_code,
        period=ctx.period,
        semantic_judge=None,  # 规则节点不消费语义判定器
    )

    rows: list[VerdictRow] = []
    for clause in ctx.catalog.clauses:
        if clause.operator == "semantic":
            continue  # CS-R14 由语义节点产出，规则节点不重复出结论
        results = run_operator(clause, context)
        for result in results:
            row = _row_from_result(clause, result, ctx)
            if clause.clause_code in exempt_codes:
                row = _replace_verdict(
                    row,
                    VERDICT_EXEMPT,
                    "",
                    {**row.operator_params, "豁免依据": f"批次豁免：{exempt_codes[clause.clause_code]}"},
                )
            elif clause.clause_code in degraded_codes:
                row = _replace_verdict(
                    row,
                    VERDICT_PENDING,
                    "E_CAPABILITY_MISSING",
                    {**row.operator_params, "缺项": "能力降级清单命中该条款，整体待人工"},
                )
            rows.append(row)
    return rows


def _row_from_result(clause: Clause, result: OperatorResult, ctx: PipelineContext) -> VerdictRow:
    source_file = result.evidence[0].source_file if result.evidence else ctx.source_file
    return VerdictRow(
        clause_code=clause.clause_code,
        basis_doc=clause.basis_doc,
        basis_no=clause.basis_no,
        basis_clause=clause.basis_clause,
        basis_text=clause.basis_summary(),
        ward_code=result.ward_code or ctx.ward_code,
        staff_id=result.staff_id,
        staff_name=result.staff_name,
        day=result.day,
        is_workday=result.is_workday,
        verdict=result.verdict,
        reason_code=result.reason_code,
        observed_count=result.observed_count,
        threshold=result.threshold,
        fixability=clause.fixability,
        rule_set_version=ctx.rule_set_version,
        source_file=source_file,
        evidence=result.evidence,
        operator_params=result.operator_params,
        decision_path=result.decision_path,
        subject_id=result.subject_id,
        subject_type=result.subject_type,
    )


def _replace_verdict(row: VerdictRow, verdict: str, reason_code: str, operator_params: dict) -> VerdictRow:
    return VerdictRow(
        clause_code=row.clause_code,
        basis_doc=row.basis_doc,
        basis_no=row.basis_no,
        basis_clause=row.basis_clause,
        basis_text=row.basis_text,
        ward_code=row.ward_code,
        staff_id=row.staff_id,
        staff_name=row.staff_name,
        day=row.day,
        is_workday=row.is_workday,
        verdict=verdict,
        reason_code=reason_code,
        observed_count=row.observed_count,
        threshold=row.threshold,
        fixability=row.fixability,
        rule_set_version=row.rule_set_version,
        source_file=row.source_file,
        evidence=row.evidence,
        operator_params=operator_params,
        decision_path=row.decision_path,
        denominator_note=row.denominator_note,
        subject_id=row.subject_id,
        subject_type=row.subject_type,
    )


# ---------------------------------------------------------------------------
# 节点 4：语义（CS-R14；判定器注入，不可达时降级续跑）
# ---------------------------------------------------------------------------


def node_semantic(ctx: PipelineContext) -> tuple[list[VerdictRow], list[str]]:
    """语义节点：逐记录调用注入的语义判定器；不可达 → 全待人工 + 降级标记。"""
    notes: list[str] = []
    semantic_clauses = [clause for clause in ctx.catalog.clauses if clause.operator == "semantic"]
    if not semantic_clauses:
        return [], notes

    judge = ctx.semantic_judge
    if judge is None:
        notes.append("语义通道未配置：CS-R14 全部待人工（降级批，不产出任何自动结论）")
    else:
        # 判定器异常按「通道不可达」降级（不猜、不中断批次）。
        def _safe_judge(clause: Clause, record: ExecutionRecord, context: OperatorContext) -> Any:
            try:
                return judge(clause, record, context)
            except Exception as exc:  # noqa: BLE001 - 语义通道故障必须降级续跑
                return {
                    "verdict": VERDICT_PENDING,
                    "reason_code": E_SEMANTIC_UNAVAILABLE,
                    "evidence_span": f"语义判定器异常：{exc}",
                }

        ctx.semantic_judge = _safe_judge

    context = OperatorContext(
        records=ctx.records,
        slots=ctx.duty_slots,
        operations=ctx.operations,
        calendar=ctx.calendar,
        degradation=ctx.degradation,
        bound_staff_ids=ctx.bound_staff_ids,
        known_staff_ids=ctx.known_staff_ids,
        conflict_groups=ctx.conflict_groups,
        conflict_evidence=ctx.conflict_evidence,
        rule_set_version=ctx.rule_set_version,
        level_mapping_version=ctx.level_mapping_version,
        ward_code=ctx.ward_code,
        period=ctx.period,
        semantic_judge=ctx.semantic_judge,
    )

    rows: list[VerdictRow] = []
    for clause in semantic_clauses:
        for result in run_operator(clause, context):
            row = _row_from_result(clause, result, ctx)
            ctx.semantic_results[result.subject_id] = row.verdict
            rows.append(row)
    return rows, notes


# ---------------------------------------------------------------------------
# 节点 5：汇总（排序 + 达成率 + decision_path 汇总）
# ---------------------------------------------------------------------------


def make_reject_row(entry: RejectEntry, ctx: PipelineContext) -> VerdictRow:
    """拒判条目 → 判定行（待人工；条款号留空 —— 记录无法归属到具体条款）。

    金标准对拍（任务 9）按 ``subject_id``（记录编号）与结论方向匹配拒判行；
    缺项说明在 ``operator_params`` 的「拒判原因」里，可直接核对。

    decision_path 记录**经过的节点序列、止于发生判断的节点**：解析节点拒判 →
    「解析」；实体绑定节点拒判 → 「解析 → 实体绑定」。
    """
    from core_system_check.engine.verdicts import EvidenceRef

    node_order = (NODE_INGEST, NODE_ENTITY, NODE_RULE, NODE_SEMANTIC, NODE_SUMMARY)
    stop = node_order.index(entry.node) if entry.node in node_order else 0
    decision_path = node_order[: stop + 1]
    evidence = (
        (EvidenceRef(entry.source_file, entry.source_line, entry.text, entry.record_id),)
        if (entry.source_line or entry.text)
        else ()
    )
    return VerdictRow(
        clause_code="",
        basis_doc="",
        basis_no="",
        basis_clause="",
        basis_text="记录级拒判（无法归属条款，见原因码与参数）",
        ward_code=entry.ward_code,
        staff_id=entry.staff_id,
        staff_name=entry.staff_name,
        day=entry.day,
        is_workday=None,
        verdict=VERDICT_PENDING,
        reason_code=entry.reason_code,
        observed_count=None,
        threshold=None,
        fixability="manual",
        rule_set_version=ctx.rule_set_version,
        source_file=entry.source_file or ctx.source_file,
        evidence=evidence,
        operator_params={
            "拒判节点": entry.node,
            "拒判原因": entry.detail,
            "记录编号": entry.record_id,
        },
        decision_path=decision_path,
        subject_id=entry.record_id,
        subject_type="record",
    )


def _sort_key(row: VerdictRow) -> tuple:
    return (
        row.clause_code,
        row.ward_code,
        row.staff_id,
        row.day.isoformat() if row.day else "",
        row.subject_id,
        row.verdict,
        row.reason_code,
    )


def node_summary(
    ctx: PipelineContext,
    rows: Sequence[VerdictRow],
    rejects: Sequence[RejectEntry],
) -> tuple[list[VerdictRow], dict[str, int]]:
    """汇总节点：拒判行 + 判定行合并排序，算条款级达成率与终到节点分布。"""
    reject_rows = [make_reject_row(entry, ctx) for entry in rejects]
    all_rows = sorted(list(reject_rows) + list(rows), key=_sort_key)
    compliance = compliance_by_clause(all_rows)
    path_summary: dict[str, int] = {}
    for row in all_rows:
        terminal = row.decision_path[-1] if row.decision_path else NODE_SUMMARY
        path_summary[terminal] = path_summary.get(terminal, 0) + 1
    return all_rows, path_summary


# ---------------------------------------------------------------------------
# 豁免解析（selectors 口径：理由为空的豁免不成立，拒判照查）
# ---------------------------------------------------------------------------


def resolve_exemptions(exemption_raw: Any) -> tuple[tuple[Exemption, ...], tuple[tuple[str, str], ...]]:
    """校验批次豁免申请，返回（生效豁免, 被拒申请 [(code, detail), ...]）。

    金标准 S6-006：豁免理由为空 → 豁免不成立（E_EXEMPT_NO_REASON /
    E_EXEMPT_MALFORMED），**拒绝豁免、按实际执行情况判定** —— 否则缺口永远查不出来。
    """
    if not exemption_raw:
        return (), ()
    entries = exemption_raw if isinstance(exemption_raw, list) else [exemption_raw]
    valid: list[Exemption] = []
    rejected: list[tuple[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            rejected.append(("E_EXEMPT_MALFORMED", f"豁免条目结构非法：{entry!r}"))
            continue
        if entry.get("requested") is False:
            continue  # 未提出豁免申请
        try:
            valid.append(
                validate_exemption(
                    {"clause_code": entry.get("clause_code", ""), "reason": entry.get("reason")}
                )
            )
        except IngestError as exc:
            rejected.append((exc.code, exc.detail or str(exc)))
    return tuple(valid), tuple(rejected)


# ---------------------------------------------------------------------------
# 公共入口
# ---------------------------------------------------------------------------


def _compute_rule_set_version(
    catalog: Catalog, calendar: Optional[EngineCalendar], level_mapping_version: str
) -> str:
    versions: list[str] = []
    if calendar is not None and calendar.registered and calendar.inner is not None:
        # WorkCalendar 的版本自带「cal-」前缀；rule_set_version 模板里另有 cal- 段，
        # 去掉重复前缀（与 test_rule_set_version 的「2026-04」形态同口径）。
        versions = sorted(
            filter(
                None,
                (
                    (calendar.inner.version_for(year) or "").removeprefix("cal-")
                    for year in calendar.covered_years()
                ),
            )
        )
    calendar_version = ";".join(versions) if versions else "未登记"
    return compute_rule_set_version(catalog, calendar_version, level_mapping_version)


def run_records(
    records: Sequence[ExecutionRecord],
    slots: Sequence[DutySlot] = (),
    operations: Sequence[OperationEvent] = (),
    *,
    catalog: Optional[Catalog] = None,
    calendar: Optional[EngineCalendar] = None,
    synonym_table: Optional[SynonymTable] = None,
    degradation: Optional[DegradationResult] = None,
    exemptions: Iterable[Any] = (),
    semantic_judge: Optional[SemanticJudge] = None,
    ward_code: str = "",
    period: str = "",
    rule_set_version: Optional[str] = None,
    source_file: str = "",
    record_rejects: Sequence[ConversionRejection] = (),
) -> PipelineResult:
    """供 CLI / 界面消费的内部结构入口：跑完五节点流水线，返回 :class:`PipelineResult`。

    * ``calendar=None`` → 按输入涉及的年度装载离线快照日历（可复现、不联网）；
      显式声明「本批不核日历口径」传 ``EngineCalendar(None)``；
    * ``rule_set_version=None`` → 按目录哈希 + 日历版本 + 级别映射版本自动计算；
    * ``exemptions`` 接受 :class:`~core_system_check.clauses.selectors.Exemption` 或映射。
    """
    if catalog is None:
        catalog = load_catalog()
    valid_exemptions, rejected_exemptions = resolve_exemptions(list(exemptions))

    if calendar is None:
        years = calendar_years_for(period, records, slots, operations)
        calendar = EngineCalendar.load(years, offline=True) if years else EngineCalendar(None)

    resolved_rule_set = rule_set_version or _compute_rule_set_version(
        catalog, calendar, LEVEL_MAPPING_VERSION
    )

    ctx = PipelineContext(
        catalog=catalog,
        ward_code=ward_code,
        period=period,
        records=list(records),
        duty_slots=list(slots),
        operations=list(operations),
        degradation=degradation,
        calendar=calendar,
        synonym_table=synonym_table,
        rule_set_version=resolved_rule_set,
        level_mapping_version=LEVEL_MAPPING_VERSION,
        exemptions=valid_exemptions,
        exemption_rejections=rejected_exemptions,
        semantic_judge=semantic_judge,
        source_file=source_file,
    )

    # 节点 1：解析（含合并 / 去重 / 口径冲突）
    parse_rejects = node_parse(ctx, record_rejects)
    # 节点 2：实体绑定（冲突拒判，短路不进规则节点）
    bind_rejects = node_bind(ctx)
    all_rejects = parse_rejects + bind_rejects

    # 节点 3：规则
    rule_rows = node_rule(ctx)
    # 节点 4：语义（不可达 → 降级续跑）
    semantic_rows, semantic_notes = node_semantic(ctx)
    # 节点 5：汇总
    final_rows, path_summary = node_summary(ctx, rule_rows + semantic_rows, all_rejects)

    degraded = semantic_judge is None and any(
        clause.operator == "semantic" for clause in catalog.clauses
    )
    result = PipelineResult(
        verdict_rows=final_rows,
        conflicts=list(ctx.merge_result.conflicts) if ctx.merge_result else [],
        rejections=list(all_rejects),
        degraded=degraded,
        degradation_notes=list(semantic_notes),
        decision_path_summary=path_summary,
        compliance={code: dict(stat) for code, stat in compliance_by_clause(final_rows).items()},
        rule_set_version=resolved_rule_set,
        calendar_registration=calendar.registration(),
        context=ctx,
    )
    return result


def run_case(
    case_input: dict,
    catalog: Optional[Catalog] = None,
    calendar: Optional[EngineCalendar] = None,
    *,
    synonym_table: Optional[SynonymTable] = None,
    semantic_judge: Optional[SemanticJudge] = None,
    source_file: str = "case_input",
) -> PipelineResult:
    """金标准对拍入口：``case_input`` 即金标准 ``input`` 形态。

    ``{ward_code, period, records[], duty_slots[], operations[], exemption?}``，
    记录携带结构化补充字段（requested_at / arrived_at / completed_at /
    rescue_ended_at / charted_at / host_staff_id / signed_by / participants /
    has_conclusion / in_chart / handled_by / handled_at / handle_note 等）。

    批次豁免申请（``input.exemption``）经 selectors 口径校验：理由为空 / 缺条款码
    → 拒绝豁免并留痕（金标准 S6-006），判定照常进行。
    """
    conversion = convert_case_input(case_input, source_file)
    exemptions, exemption_rejections = resolve_exemptions(conversion.exemption)

    result = run_records(
        conversion.records,
        conversion.duty_slots,
        conversion.operations,
        catalog=catalog,
        calendar=calendar,
        synonym_table=synonym_table,
        exemptions=exemptions,
        semantic_judge=semantic_judge,
        ward_code=conversion.ward_code,
        period=conversion.period,
        source_file=source_file,
        record_rejects=conversion.record_rejections,
    )
    result.case_conversion = conversion
    # 排班 / 手术转换拒收：只进拒判清单（不落成判定行 —— 它们不是可归属的记录）。
    for rejection in list(conversion.slot_rejections) + list(conversion.operation_rejections):
        raw = rejection.raw or {}
        result.rejections.append(
            RejectEntry(
                node=NODE_INGEST,
                reason_code=rejection.reason_code,
                detail=rejection.detail,
                record_id=str(raw.get("record_id") or raw.get("operation_no") or "").strip(),
                ward_code=conversion.ward_code,
                staff_id=str(raw.get("staff_id") or "").strip(),
                source_file=source_file,
                source_line=rejection.source_line,
            )
        )
    if exemption_rejections:
        # 被拒的豁免申请同时挂到上下文留痕（run_records 只收到生效豁免）。
        result.context.exemption_rejections = tuple(
            list(result.context.exemption_rejections) + list(exemption_rejections)
        )
        for code, detail in exemption_rejections:
            result.rejections.append(
                RejectEntry(
                    node=NODE_INGEST,
                    reason_code=code,
                    detail=f"批次豁免申请被拒：{detail}",
                    source_file=source_file,
                )
            )
    return result


__all__ = [
    "PipelineContext",
    "PipelineResult",
    "RejectEntry",
    "SemanticJudge",
    "node_parse",
    "node_bind",
    "node_rule",
    "node_semantic",
    "node_summary",
    "resolve_exemptions",
    "run_case",
    "run_records",
    "NODE_INGEST",
    "NODE_ENTITY",
    "NODE_RULE",
    "NODE_SEMANTIC",
    "NODE_SUMMARY",
]
