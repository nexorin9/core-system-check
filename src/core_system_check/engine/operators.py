"""判定算子框架与算子族（任务 27 / 28 / 29 · M-C 判定内核）。

算子框架规定三件事：

* **入参**：结构化记录（:class:`~core_system_check.adapters.base.ExecutionRecord`）
  ＋ 排班槽位 ＋ 手术事件 ＋ 口径（条款目录、规则集版本、级别映射版本、工作日历、
  能力降级清单、绑定结果），统一装进 :class:`OperatorContext`；
* **出参**：:class:`OperatorResult` —— 结论 ＋ 依据（证据行）＋ 参数（operator_params，
  含口径版本留痕）＋ 可否判定；
* **不可判定态的表达**：``verdict=待人工 + reason_code + 缺项说明``（写在
  operator_params 的「缺项」里）—— 不是失败，也不是猜一个结论，在导出与达成率里单列。

框架支撑七个算子族（与 ``clauses/binding.py`` 的 OPERATOR_CONTRACT 一一对应）：

===========================  ==========================================
算子                          条款
===========================  ==========================================
daily_frequency               CS-R01 工作日查房 ≥2 次/日、CS-R02 非工作日 ≥1 次/日
weekly_level_frequency        CS-R03 最高级别每周 ≥2、CS-R04 中间级别每周 ≥3
deadline                      CS-R05 术后 24h 术者查房、CS-R06 急会诊 10min 到位、
                              CS-R07 普通会诊 24h 完成、CS-R09 抢救记录 6h 入病历
participant_count             CS-R08 疑难病例讨论 ≥2 名主治及以上
element_completeness          CS-R12 危急值三要素、CS-R13 抢救主持人审核签字
existence_check               CS-R10 术前讨论存在且术者参加、CS-R11 结论记入病历
semantic                      CS-R14 语义判定（**由流水线注入判定器，算子层只留接口**，
                              不 import semantics/ —— 语义通道由并行代理负责）
===========================  ==========================================

边界口径（写死且由 tests/test_operators_*.py 断言）：

* 跨零点归**自然日**（``ExecutionRecord.day`` = occurred_at 的自然日；抢救跨零点
  按同一场抢救计算时限，不按自然日拆，见金标准 S4-006）；
* **调休上班日算工作日**：is_workday 来自排班槽位或日历，**二者冲突时以排班槽位为准**
  并在 operator_params 留痕（院内停诊 / 补班以排班表为登记口径，金标准 S1-014 /
  S1-015 / S3-009 / S3-010 同此纪律）；
* **无排班记录的日子不计入工作日基数**（E_ROSTER_MISSING 待人工，不按周一到周五推断）；
* **同一查房事件的重复记录合并为一次有效查房**：同 record_id 去重计次；不同 record_id
  的不同查房正常计次（不把所有人的查房合成一次）。同 record_id 但内容冲突的记录由
  合并节点（engine/merge.py）标口径冲突拒判，不进算子；
* 正文含计划性表述（needs_semantic）的记录**不计入次数**，该组待人工
  （E_SEMANTIC_PENDING），是否构成一次真实执行交由 CS-R14 语义通道判定；
* 阈值从条款目录取，**不写死在算子里**；目录未登记阈值 → 待人工 E_THRESHOLD_UNRESOLVED；
* 时限条款**恰好等于阈值按制度口径判达标**（「24 小时内」含 24h、「10 分钟到位」含 10min）；
  目标时刻早于基准时刻（负时间差）→ 待人工 E_NEGATIVE_TIME_DELTA（时间序异常）。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable, Optional, Sequence

from core_system_check.adapters.base import (
    DutySlot,
    ExecutionRecord,
    OperationEvent,
)
from core_system_check.clauses.catalog import Clause
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    EvidenceRef,
)

#: 计入「查房次数」的记录类型。
ROUND_TYPES = {"查房", "查房记录", "round"}
#: 会诊族（CS-R06 / CS-R07）。``会诊申请单`` 等族内非执行形态在算子里拒判。
CONSULT_TYPES = {"会诊", "consult"}
CONSULT_FAMILY_PREFIX = "会诊"
#: 抢救族（CS-R09 / CS-R13）。
RESCUE_TYPES = {"抢救", "rescue"}
#: 疑难病例讨论族（CS-R08）。
DISCUSSION_TYPES = {"疑难病例讨论", "case_discussion"}
#: 术前讨论族（CS-R10 / CS-R11）。
PREOP_TYPES = {"术前讨论", "preop_discussion"}
#: 危急值族（CS-R12）。
CRITICAL_TYPES = {"危急值", "critical_value"}

#: 流水线节点（任务 8：解析 → 实体绑定 → 规则 → 语义 → 汇总）。
NODE_INGEST = "解析"
NODE_ENTITY = "实体绑定"
NODE_RULE = "规则"
NODE_SEMANTIC = "语义"
NODE_SUMMARY = "汇总"

#: 判定行 decision_path 的常用前缀（规则节点 / 语义节点产出的行）。
PATH_RULE = (NODE_INGEST, NODE_ENTITY, NODE_RULE)
PATH_SEMANTIC = (NODE_INGEST, NODE_ENTITY, NODE_SEMANTIC)

# ---------------------------------------------------------------------------
# 口径映射（级别 / 职称）—— 版本随判定行留痕
# ---------------------------------------------------------------------------

#: 排班 staff_level 实际取值 → 查房级别（目录 level 字段用「高级 / 中级」）。
#: **级别口径缺失或取值不在映射表 → 不可判定「口径未登记」，不按最低级别兜底**
#: （金标准 S7-004：级别列空白应判不出，不得凭空造出一堆不达标）。
LEVEL_MAPPING: dict[str, str] = {
    "高": "高级",
    "中": "中级",
    "低": "初级",
}

#: 级别映射口径版本（rule_set_version 的 lvl 段；变更映射必须抬版本）。
LEVEL_MAPPING_VERSION = "v1"

#: 职称等级（数值越大级别越高）。CS-R08「主治及以上」计数口径。
TITLE_RANKS: dict[str, int] = {
    "住院医师": 1,
    "主治医师": 2,
    "副主任医师": 3,
    "主任医师": 4,
}

#: 目录 min_title → 任职等级门槛。
MIN_TITLE_RANKS: dict[str, int] = {
    "住院医师及以上": 1,
    "主治医师及以上": 2,
    "副主任医师及以上": 3,
    "主任医师及以上": 4,
}

#: CS-R12 三要素名 → ExecutionRecord 字段。
ELEMENT_FIELD_MAP: dict[str, str] = {
    "人员": "handled_by",
    "时间": "handled_at",
    "内容": "handle_note",
}

#: 时限单位 → 秒。
_UNIT_SECONDS = {"minute": 60, "hour": 3600, "day": 86400}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _type_of(record: ExecutionRecord) -> str:
    return (record.record_type or "").strip()


def _is_round(record: ExecutionRecord) -> bool:
    return _type_of(record) in ROUND_TYPES


def _in_types(record: ExecutionRecord, types: set[str]) -> bool:
    return _type_of(record) in types


def _record_evidence(record: ExecutionRecord, text: str = "") -> EvidenceRef:
    return EvidenceRef(
        record.source_file,
        record.source_line,
        text or record.text,
        record.record_id,
    )


def _dedupe_by_record_id(records: Iterable[ExecutionRecord]) -> list[ExecutionRecord]:
    """同 record_id 去重（同一查房事件的重复记录合并为一次有效查房）。

    保留首条（按输入顺序）；不同 record_id 的记录正常保留。内容冲突的重复编号
    由合并节点拒判（engine/merge.py），不会走到这里。
    """
    seen: set[str] = set()
    out: list[ExecutionRecord] = []
    for record in records:
        rid = (record.record_id or "").strip()
        if rid and rid in seen:
            continue
        if rid:
            seen.add(rid)
        out.append(record)
    return out


def _threshold_seconds(threshold: Any) -> Optional[int]:
    """``{amount, unit}`` → 秒；形态非法返回 None（调用方判 E_THRESHOLD_UNRESOLVED）。"""
    if not isinstance(threshold, dict):
        return None
    amount = threshold.get("amount")
    unit = threshold.get("unit")
    if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        return None
    if unit not in _UNIT_SECONDS:
        return None
    return amount * _UNIT_SECONDS[unit]


def _threshold_text(threshold: Any) -> str:
    if isinstance(threshold, dict):
        return f"{threshold.get('amount')} {threshold.get('unit')}"
    return str(threshold)


def _is_int_threshold(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _minute_precision(record: ExecutionRecord, field_name: str) -> bool:
    """补充时间字段的分钟精度标记。

    键缺失（内部构造 / 适配层未交付精度信息）按分钟精度对待 —— 与
    ``ExecutionRecord.minute_precision`` 缺省 True 同口径；转换层
    （engine/gold_bridge.py）对交付的时间串按实际形态填标记。
    """
    flags = getattr(record, "time_precision_flags", None) or {}
    return bool(flags.get(field_name, True))


def _slot_staff_name(slots: Sequence[DutySlot], ward_code: str, staff_id: str) -> str:
    for slot in slots:
        if slot.ward_code == ward_code and slot.staff_id == staff_id:
            return slot.staff_name
    return ""


def _calendar_workday(ctx: "OperatorContext", day: Optional[date]) -> Optional[bool]:
    """有日历且覆盖该日时返回工作日口径，否则 None（不猜）。"""
    if ctx.calendar is None or day is None:
        return None
    return ctx.calendar.is_workday(day)


# ---------------------------------------------------------------------------
# 算子上下文与结果
# ---------------------------------------------------------------------------


@dataclass
class OperatorContext:
    """算子入参的统一载体（任务 27 步骤 1）。

    ``records`` 是解析 + 合并 + 绑定之后仍可判定的记录（冲突记录已被流水线
    短路成拒判行，不进算子）；``bound_staff_ids`` / ``known_staff_ids`` 由
    实体绑定节点填充（前者 = 同义词表/排班正向绑定的工号，后者 = 排班 ∪ 手术台账
    ∪ 同义词表可佐证身份的工号集合）。
    """

    records: Sequence[ExecutionRecord]
    slots: Sequence[DutySlot] = ()
    operations: Sequence[OperationEvent] = ()
    #: engine.calendar.EngineCalendar | None —— 未注入 = 本次批次不核日历口径。
    calendar: Any = None
    #: adapters.capability.DegradationResult | None —— 能力降级清单（流水线消费）。
    degradation: Any = None
    bound_staff_ids: frozenset[str] = frozenset()
    known_staff_ids: frozenset[str] = frozenset()
    #: 口径冲突组（解析节点短路掉的冲突记录所属 (病区, 医师, 日)）——
    #: 这些组当日存在「说法不一致」的记录，次数无从计起，判待人工不择一。
    conflict_groups: frozenset[tuple[str, str, date]] = frozenset()
    #: 冲突组 → 冲突记录证据（判定行回指用）。
    conflict_evidence: dict[tuple[str, str, date], tuple] = field(default_factory=dict)
    rule_set_version: str = ""
    level_mapping_version: str = LEVEL_MAPPING_VERSION
    ward_code: str = ""
    period: str = ""
    #: 语义判定器（流水线注入；None = 语义通道不可达 → CS-R14 全待人工）。
    semantic_judge: Optional[Callable[..., Any]] = None


@dataclass(frozen=True)
class OperatorResult:
    """单个判定对象的结论（组级 / 记录级 / 手术级）。"""

    clause_code: str
    ward_code: str
    staff_id: str
    staff_name: str
    day: Optional[date]
    is_workday: Optional[bool]
    verdict: str
    reason_code: str
    observed_count: Optional[int]
    threshold: Any
    evidence: tuple[EvidenceRef, ...]
    operator_params: dict
    decision_path: tuple[str, ...]
    #: 判定对象标识：record_id / operation_no / 聚合组键。
    subject_id: str = ""
    #: 对象种类：record / operation / group。
    subject_type: str = ""


class Operator:
    """算子基类：``run(clause, context) -> list[OperatorResult]``。"""

    name: str = ""

    def run(
        self, clause: Clause, context: OperatorContext
    ) -> list[OperatorResult]:  # pragma: no cover - 抽象基类
        raise NotImplementedError


def _base_params(clause: Clause, context: OperatorContext, extra: dict) -> dict:
    params = {
        "条款": clause.clause_code,
        "规则集版本": context.rule_set_version,
        "级别映射版本": context.level_mapping_version,
    }
    params.update(extra)
    return params


# ---------------------------------------------------------------------------
# 频次算子（CS-R01 / CS-R02）
# ---------------------------------------------------------------------------


class DailyFrequencyOperator(Operator):
    """按日频次算子：(病区, 医师, 日) 聚合合格查房次数，与目录阈值比较。

    候选组 = 排班槽位 ∪ 有记录的组（缺排班的组也要出现，判「待人工」而不是消失）；
    条款的 workday 参数与当日排班口径不符 → 该组对本条款不适用（单列不计入达成率）。
    """

    name = "daily_frequency"

    def run(
        self, clause: Clause, context: OperatorContext
    ) -> list[OperatorResult]:
        roster: dict[tuple[str, str, date], DutySlot] = {}
        for slot in context.slots:
            roster[(slot.ward_code, slot.staff_id, slot.day)] = slot

        grouped: dict[tuple[str, str, date], list[ExecutionRecord]] = defaultdict(list)
        for record in context.records:
            if not _is_round(record):
                continue
            grouped[(record.ward_code, record.staff_id, record.day)].append(record)

        keys = sorted(set(roster) | set(grouped), key=lambda item: (item[0], item[1], item[2]))
        results: list[OperatorResult] = []
        for key in keys:
            ward_code, staff_id, day = key
            slot = roster.get(key)
            members = _dedupe_by_record_id(grouped.get(key, []))
            dropped_duplicates = len(grouped.get(key, [])) - len(members)
            staff_name = slot.staff_name if slot else (members[0].staff_name if members else "")

            if slot is None:
                results.append(
                    OperatorResult(
                        clause_code=clause.clause_code,
                        ward_code=ward_code,
                        staff_id=staff_id,
                        staff_name=staff_name,
                        day=day,
                        is_workday=None,
                        verdict=VERDICT_PENDING,
                        reason_code="E_ROSTER_MISSING",
                        observed_count=None,
                        threshold=clause.threshold,
                        evidence=tuple(_record_evidence(r) for r in members),
                        operator_params=_base_params(
                            clause,
                            context,
                            {
                                "group": f"{ward_code}/{staff_id}/{day.isoformat()}",
                                "缺项": "该日无排班记录，工作日口径未登记",
                                **({"同编号重复合并": str(dropped_duplicates)} if dropped_duplicates else {}),
                            },
                        ),
                        decision_path=PATH_RULE,
                        subject_id=f"{ward_code}/{staff_id}/{day.isoformat()}",
                        subject_type="group",
                    )
                )
                continue

            if clause.workday is not None and slot.is_workday != clause.workday:
                # 该条款对当日不适用（工作日条款不判非工作日，反之亦然）—— 单列不计入达成率
                continue

            # 口径冲突传导（任务 31）：该组当日存在被解析节点短路的同编号冲突记录 →
            # 次数无从计起，拒判进待人工，不择一（金标准 S3-012 / S7-003 同此纪律）。
            conflict_key = (ward_code, staff_id, day)
            if conflict_key in context.conflict_groups:
                conflict_ev = tuple(context.conflict_evidence.get(conflict_key, ()))
                results.append(
                    OperatorResult(
                        clause_code=clause.clause_code,
                        ward_code=ward_code,
                        staff_id=staff_id,
                        staff_name=staff_name,
                        day=day,
                        is_workday=slot.is_workday,
                        verdict=VERDICT_PENDING,
                        reason_code="E_SOURCE_CONFLICT",
                        observed_count=None,
                        threshold=clause.threshold,
                        evidence=conflict_ev + tuple(_record_evidence(r) for r in members),
                        operator_params=_base_params(
                            clause,
                            context,
                            {
                                "group": f"{ward_code}/{staff_id}/{day.isoformat()}",
                                "缺项": "该日存在同编号口径冲突记录（解析节点已拒判，见冲突清单），查房次数无从计起，不择一",
                            },
                        ),
                        decision_path=PATH_RULE,
                        subject_id=f"{ward_code}/{staff_id}/{day.isoformat()}",
                        subject_type="group",
                    )
                )
                continue

            # 阈值口径前置：目录未登记阈值 → 不可判定，不猜（任务 27 步骤 4）
            if not _is_int_threshold(clause.threshold):
                results.append(
                    self._pending(
                        clause,
                        context,
                        ward_code,
                        staff_id,
                        staff_name,
                        day,
                        slot,
                        members,
                        "E_THRESHOLD_UNRESOLVED",
                        f"条款目录未登记「{clause.clause_code}」的阈值，缺阈值不猜",
                        dedup_note=dropped_duplicates,
                    )
                )
                continue

            # 日历口径核对（任务 30）：注入了日历但该日不在覆盖范围 → 待人工「口径未登记」；
            # 排班与日历冲突 → 以排班为准并留痕。
            calendar_note = ""
            if context.calendar is not None:
                cal_value = context.calendar.is_workday(day)
                if cal_value is None:
                    results.append(
                        self._pending(
                            clause,
                            context,
                            ward_code,
                            staff_id,
                            staff_name,
                            day,
                            slot,
                            members,
                            "E_CALENDAR_UNREGISTERED",
                            "工作日历口径未登记（版本缺失或该年度未覆盖），不得按默认工作日处理",
                            dedup_note=dropped_duplicates,
                        )
                    )
                    continue
                if cal_value != slot.is_workday:
                    calendar_note = "排班与日历冲突，以排班槽位为准"
            cal_marker = (
                context.calendar.row_marker(day) if context.calendar is not None else {}
            )

            pending = [r for r in members if r.needs_semantic]
            confirmed = [r for r in members if not r.needs_semantic]
            if pending:
                results.append(
                    OperatorResult(
                        clause_code=clause.clause_code,
                        ward_code=ward_code,
                        staff_id=staff_id,
                        staff_name=staff_name,
                        day=day,
                        is_workday=slot.is_workday,
                        verdict=VERDICT_PENDING,
                        reason_code="E_SEMANTIC_PENDING",
                        observed_count=len(confirmed),
                        threshold=clause.threshold,
                        evidence=tuple(_record_evidence(r) for r in pending),
                        operator_params=_base_params(
                            clause,
                            context,
                            {
                                "group": f"{ward_code}/{staff_id}/{day.isoformat()}",
                                "已确认次数": str(len(confirmed)),
                                "待语义确认": str(len(pending)),
                                "提示": f"正文含计划性表述「{pending[0].semantic_hint}」",
                                "缺项": "计划性表述是否构成一次真实执行待语义通道判定",
                                **({"同编号重复合并": str(dropped_duplicates)} if dropped_duplicates else {}),
                                **({"日历核对": calendar_note} if calendar_note else {}),
                                **({"日历口径": cal_marker.get("label", "")} if cal_marker.get("label") else {}),
                            },
                        ),
                        decision_path=PATH_RULE,
                        subject_id=f"{ward_code}/{staff_id}/{day.isoformat()}",
                        subject_type="group",
                    )
                )
                continue

            observed = len(confirmed)
            evidence = tuple(_record_evidence(r) for r in confirmed)
            if not evidence and slot.source_line:
                evidence = (
                    EvidenceRef(
                        slot.source_file,
                        slot.source_line,
                        f"排班：{slot.staff_name}（{slot.staff_id}）{day.isoformat()} {slot.shift}，当日无查房记录",
                        "",
                    ),
                )
            passed = observed >= clause.threshold
            results.append(
                OperatorResult(
                    clause_code=clause.clause_code,
                    ward_code=ward_code,
                    staff_id=staff_id,
                    staff_name=staff_name,
                    day=day,
                    is_workday=slot.is_workday,
                    verdict=VERDICT_PASS if passed else VERDICT_FAIL,
                    reason_code="" if passed else "E_BELOW_THRESHOLD",
                    observed_count=observed,
                    threshold=clause.threshold,
                    evidence=evidence,
                    operator_params=_base_params(
                        clause,
                        context,
                        {
                            "group": f"{ward_code}/{staff_id}/{day.isoformat()}",
                            "观察次数": str(observed),
                            "阈值": str(clause.threshold),
                            "工作日": "是" if slot.is_workday else "否",
                            **({"同编号重复合并": str(dropped_duplicates)} if dropped_duplicates else {}),
                            **({"日历核对": calendar_note} if calendar_note else {}),
                            **({"日历口径": cal_marker.get("label", "")} if cal_marker.get("label") else {}),
                        },
                    ),
                    decision_path=PATH_RULE,
                    subject_id=f"{ward_code}/{staff_id}/{day.isoformat()}",
                    subject_type="group",
                )
            )
        return results

    def _pending(
        self,
        clause: Clause,
        context: OperatorContext,
        ward_code: str,
        staff_id: str,
        staff_name: str,
        day: date,
        slot: DutySlot,
        members: Sequence[ExecutionRecord],
        reason_code: str,
        missing_note: str,
        dedup_note: int = 0,
    ) -> OperatorResult:
        return OperatorResult(
            clause_code=clause.clause_code,
            ward_code=ward_code,
            staff_id=staff_id,
            staff_name=staff_name,
            day=day,
            is_workday=slot.is_workday,
            verdict=VERDICT_PENDING,
            reason_code=reason_code,
            observed_count=None,
            threshold=clause.threshold,
            evidence=tuple(_record_evidence(r) for r in members),
            operator_params=_base_params(
                clause,
                context,
                {
                    "group": f"{ward_code}/{staff_id}/{day.isoformat()}",
                    "缺项": missing_note,
                    **({"同编号重复合并": str(dedup_note)} if dedup_note else {}),
                },
            ),
            decision_path=PATH_RULE,
            subject_id=f"{ward_code}/{staff_id}/{day.isoformat()}",
            subject_type="group",
        )


# ---------------------------------------------------------------------------
# 级别算子（CS-R03 / CS-R04）
# ---------------------------------------------------------------------------


class WeeklyLevelFrequencyOperator(Operator):
    """按周级别频次算子：(病区, 医师, ISO 自然周) 聚合查房次数，与级别阈值比较。

    * 级别取自排班 ``staff_level``，经 :data:`LEVEL_MAPPING` 映射到目录 ``level``
      口径（高→高级、中→中级、低→初级）；**缺失或不在映射表 → 待人工
      E_LEVEL_UNREGISTERED，不按最低级别兜底**；
    * 周键用 ``isocalendar()`` 的 ``(year, week)``：**跨年周以 ISO 周为准、不得
      重复计数**（2025-12-29 落在 ISO 2026 年第 1 周，与 2026-01-05 所在周是
      两个不同的周 —— 金标准 S7-005）；跨月周正常归属；
    * ``level_mapping_version`` 作为口径参数随判定行留痕。
    """

    name = "weekly_level_frequency"

    def run(self, clause: Clause, context: OperatorContext) -> list[OperatorResult]:
        roster: dict[tuple[str, str], list[DutySlot]] = defaultdict(list)
        for slot in context.slots:
            roster[(slot.ward_code, slot.staff_id)].append(slot)
        for slots in roster.values():
            slots.sort(key=lambda s: s.day)

        grouped: dict[tuple[str, str, int, int], list[ExecutionRecord]] = defaultdict(list)
        for record in context.records:
            if not _is_round(record):
                continue
            iso_year, iso_week, _ = record.day.isocalendar()
            grouped[(record.ward_code, record.staff_id, iso_year, iso_week)].append(record)

        results: list[OperatorResult] = []
        for key in sorted(grouped, key=lambda item: (item[0], item[1], item[2], item[3])):
            ward_code, staff_id, iso_year, iso_week = key
            slots = roster.get((ward_code, staff_id))
            if not slots:
                # 无排班 → 级别口径与工作日口径都无从登记；日频次算子已对该组
                # 出 E_ROSTER_MISSING 待人工，周级别算子不重复造行。
                continue
            monday = date.fromisocalendar(iso_year, iso_week, 1)
            # 口径冲突传导：该自然周内任一日存在被短路的冲突记录 → 周次数无从计起。
            conflict_refs: list = []
            for offset in range(7):
                conflict_key = (ward_code, staff_id, monday + timedelta(days=offset))
                if conflict_key in context.conflict_groups:
                    conflict_refs.extend(context.conflict_evidence.get(conflict_key, ()))
            if conflict_refs:
                results.append(
                    OperatorResult(
                        clause_code=clause.clause_code,
                        ward_code=ward_code,
                        staff_id=staff_id,
                        staff_name=slots[0].staff_name,
                        day=monday,
                        is_workday=None,
                        verdict=VERDICT_PENDING,
                        reason_code="E_SOURCE_CONFLICT",
                        observed_count=None,
                        threshold=clause.threshold,
                        evidence=tuple(conflict_refs),
                        operator_params=_base_params(
                            clause,
                            context,
                            {
                                "group": f"{ward_code}/{staff_id}/{iso_year}-W{iso_week:02d}",
                                "缺项": "该自然周内存在同编号口径冲突记录（解析节点已拒判），周查房次数无从计起，不择一",
                            },
                        ),
                        decision_path=PATH_RULE,
                        subject_id=f"{ward_code}/{staff_id}/{iso_year}-W{iso_week:02d}",
                        subject_type="group",
                    )
                )
                continue
            members = _dedupe_by_record_id(grouped[key])
            dropped = len(grouped[key]) - len(members)
            staff_name = slots[0].staff_name
            level_raw = (slots[0].staff_level or "").strip()
            mapped = LEVEL_MAPPING.get(level_raw)
            week_label = f"{iso_year}-W{iso_week:02d}"
            base_extra = {
                "group": f"{ward_code}/{staff_id}/{week_label}",
                "ISO周": week_label,
                "级别口径": level_raw or "（空）",
                "级别映射版本": context.level_mapping_version,
                **({"同编号重复合并": str(dropped)} if dropped else {}),
            }

            if mapped is None:
                results.append(
                    OperatorResult(
                        clause_code=clause.clause_code,
                        ward_code=ward_code,
                        staff_id=staff_id,
                        staff_name=staff_name,
                        day=monday,
                        is_workday=None,
                        verdict=VERDICT_PENDING,
                        reason_code="E_LEVEL_UNREGISTERED",
                        observed_count=None,
                        threshold=clause.threshold,
                        evidence=tuple(_record_evidence(r) for r in members),
                        operator_params=_base_params(
                            clause,
                            context,
                            {
                                **base_extra,
                                "缺项": "排班级别口径缺失或取值不在映射表（高/中/低），不按最低级别兜底",
                            },
                        ),
                        decision_path=PATH_RULE,
                        subject_id=f"{ward_code}/{staff_id}/{week_label}",
                        subject_type="group",
                    )
                )
                continue

            if mapped != (clause.level or ""):
                # 该条款的级别不适用（如「初级」医师不挂 CS-R03/R04）—— 单列不判。
                continue

            if not _is_int_threshold(clause.threshold):
                results.append(
                    OperatorResult(
                        clause_code=clause.clause_code,
                        ward_code=ward_code,
                        staff_id=staff_id,
                        staff_name=staff_name,
                        day=monday,
                        is_workday=None,
                        verdict=VERDICT_PENDING,
                        reason_code="E_THRESHOLD_UNRESOLVED",
                        observed_count=None,
                        threshold=clause.threshold,
                        evidence=tuple(_record_evidence(r) for r in members),
                        operator_params=_base_params(
                            clause, context, {**base_extra, "缺项": "条款目录未登记阈值，缺阈值不猜"}
                        ),
                        decision_path=PATH_RULE,
                        subject_id=f"{ward_code}/{staff_id}/{week_label}",
                        subject_type="group",
                    )
                )
                continue

            pending = [r for r in members if r.needs_semantic]
            confirmed = [r for r in members if not r.needs_semantic]
            if pending:
                results.append(
                    OperatorResult(
                        clause_code=clause.clause_code,
                        ward_code=ward_code,
                        staff_id=staff_id,
                        staff_name=staff_name,
                        day=monday,
                        is_workday=None,
                        verdict=VERDICT_PENDING,
                        reason_code="E_SEMANTIC_PENDING",
                        observed_count=len(confirmed),
                        threshold=clause.threshold,
                        evidence=tuple(_record_evidence(r) for r in pending),
                        operator_params=_base_params(
                            clause,
                            context,
                            {
                                **base_extra,
                                "映射级别": mapped,
                                "已确认次数": str(len(confirmed)),
                                "待语义确认": str(len(pending)),
                                "缺项": "计划性表述是否构成一次真实查房待语义通道判定",
                            },
                        ),
                        decision_path=PATH_RULE,
                        subject_id=f"{ward_code}/{staff_id}/{week_label}",
                        subject_type="group",
                    )
                )
                continue

            observed = len(confirmed)
            passed = observed >= clause.threshold
            evidence = tuple(_record_evidence(r) for r in confirmed)
            results.append(
                OperatorResult(
                    clause_code=clause.clause_code,
                    ward_code=ward_code,
                    staff_id=staff_id,
                    staff_name=staff_name,
                    day=monday,
                    is_workday=None,
                    verdict=VERDICT_PASS if passed else VERDICT_FAIL,
                    reason_code="" if passed else "E_BELOW_THRESHOLD",
                    observed_count=observed,
                    threshold=clause.threshold,
                    evidence=evidence,
                    operator_params=_base_params(
                        clause,
                        context,
                        {
                            **base_extra,
                            "映射级别": mapped,
                            "观察次数": str(observed),
                            "阈值": str(clause.threshold),
                        },
                    ),
                    decision_path=PATH_RULE,
                    subject_id=f"{ward_code}/{staff_id}/{week_label}",
                    subject_type="group",
                )
            )
        return results


# ---------------------------------------------------------------------------
# 时限算子（CS-R05 / CS-R06 / CS-R07 / CS-R09）
# ---------------------------------------------------------------------------


class DeadlineOperator(Operator):
    """时限算子：时间差比较，阈值从条款目录取（deadline_id 分派）。

    * ``postop_round``（CS-R05）：查房人 == 手术术者（实体绑定归一后的 staff_id）
      且 0 ≤ 查房时刻 − 手术结束 ≤ 24h；术者身份未绑定 → 待人工 E_ENTITY_UNBOUND。
    * ``emergency_consult``（CS-R06）：arrived_at − requested_at ≤ 10min；
      缺到场/请求时刻 → 待人工；负时间差 → 待人工（时间序异常）。
    * ``routine_consult``（CS-R07）：completed_at − requested_at ≤ 24h。
    * ``rescue_chart``（CS-R09）：charted_at − rescue_ended_at ≤ 6h ∧ 分钟精度 ∧
      主持人签名存在；缺任一项待人工并说明缺哪项。

    **恰好等于阈值判达标**（制度口径「X 小时内」含 X）。
    """

    name = "deadline"

    def run(self, clause: Clause, context: OperatorContext) -> list[OperatorResult]:
        seconds = _threshold_seconds(clause.threshold)
        deadline_id = (clause.deadline_id or "").strip()
        if seconds is None:
            # 阈值形态非法：逐对象出待人工（缺阈值不猜）。
            return [
                OperatorResult(
                    clause_code=clause.clause_code,
                    ward_code=context.ward_code,
                    staff_id="",
                    staff_name="",
                    day=None,
                    is_workday=None,
                    verdict=VERDICT_PENDING,
                    reason_code="E_THRESHOLD_UNRESOLVED",
                    observed_count=None,
                    threshold=clause.threshold,
                    evidence=(),
                    operator_params=_base_params(
                        clause, context, {"缺项": f"目录阈值形态非法：{clause.threshold!r}，缺阈值不猜"}
                    ),
                    decision_path=PATH_RULE,
                )
            ]
        if deadline_id == "postop_round":
            return self._postop_round(clause, context, seconds)
        if deadline_id == "emergency_consult":
            return self._consult(clause, context, seconds, urgent=True)
        if deadline_id == "routine_consult":
            return self._consult(clause, context, seconds, urgent=False)
        if deadline_id == "rescue_chart":
            return self._rescue_chart(clause, context, seconds)
        from core_system_check.errors import IngestError

        raise IngestError(
            "E_PARAM_MISSING",
            f"{clause.clause_code} 的 deadline_id「{deadline_id}」不是已登记的时限口径",
        )

    # -- CS-R05 ----------------------------------------------------------------

    def _postop_round(
        self, clause: Clause, context: OperatorContext, seconds: int
    ) -> list[OperatorResult]:
        rounds = [r for r in context.records if _is_round(r)]
        results: list[OperatorResult] = []
        for op in sorted(context.operations, key=lambda o: o.operation_no):
            surgeon = (op.staff_id or "").strip()
            op_evidence = EvidenceRef(
                op.source_file or context.ward_code,
                op.source_line,
                (
                    f"手术：{op.operation_no} 术者 {surgeon} "
                    f"{op.started_at:%Y-%m-%d %H:%M}–{op.ended_at:%Y-%m-%d %H:%M} "
                    f"急诊={'是' if op.is_emergency else '否'}"
                ),
                op.operation_no,
            )
            staff_name = _slot_staff_name(context.slots, context.ward_code, surgeon)
            common = {
                "手术编号": op.operation_no,
                "术者": surgeon,
                "时限": _threshold_text(clause.threshold),
                "术后查房窗口": f"{op.ended_at:%Y-%m-%d %H:%M} 起 {seconds // 3600} 小时内",
            }
            if op.is_emergency:
                common["急诊说明"] = "急诊手术：术后 24h 查房要求同样适用（制度未对 CS-R05 设急诊豁免）"

            if surgeon not in context.known_staff_ids:
                results.append(
                    self._row(
                        clause,
                        context,
                        op.started_at.date(),
                        _calendar_workday(context, op.started_at.date()),
                        VERDICT_PENDING,
                        "E_ENTITY_UNBOUND",
                        None,
                        clause.threshold,
                        (op_evidence,),
                        _base_params(clause, context, {**common, "缺项": f"术者身份未绑定：工号 {surgeon} 在排班/手术台账/同义词表中无对应登记"}),
                        subject_id=op.operation_no,
                        subject_type="operation",
                        staff_id=surgeon,
                        staff_name=staff_name,
                    )
                )
                continue

            window_end = op.ended_at + timedelta(seconds=seconds)
            candidates = [
                r
                for r in rounds
                if op.ended_at <= r.occurred_at <= window_end
            ]
            matched = [r for r in candidates if (r.staff_id or "").strip() == surgeon]
            if matched:
                results.append(
                    self._row(
                        clause,
                        context,
                        op.started_at.date(),
                        _calendar_workday(context, op.started_at.date()),
                        VERDICT_PASS,
                        "",
                        len(matched),
                        clause.threshold,
                        tuple(_record_evidence(r) for r in matched) + (op_evidence,),
                        _base_params(clause, context, {**common, "观察次数": str(len(matched))}),
                        subject_id=op.operation_no,
                        subject_type="operation",
                        staff_id=surgeon,
                        staff_name=staff_name,
                    )
                )
                continue

            unbound = [
                r for r in candidates if (r.staff_id or "").strip() not in context.bound_staff_ids
            ]
            if unbound:
                results.append(
                    self._row(
                        clause,
                        context,
                        op.started_at.date(),
                        _calendar_workday(context, op.started_at.date()),
                        VERDICT_PENDING,
                        "E_ENTITY_UNBOUND",
                        len(candidates),
                        clause.threshold,
                        tuple(_record_evidence(r) for r in unbound) + (op_evidence,),
                        _base_params(
                            clause,
                            context,
                            {**common, "缺项": "窗口内查房记录的身份未绑定，无法确认是否术者本人查房"},
                        ),
                        subject_id=op.operation_no,
                        subject_type="operation",
                        staff_id=surgeon,
                        staff_name=staff_name,
                    )
                )
                continue

            results.append(
                self._row(
                    clause,
                    context,
                    op.started_at.date(),
                    _calendar_workday(context, op.started_at.date()),
                    VERDICT_FAIL,
                    "E_SURGEON_ROUND_NOT_FOUND",
                    0,
                    clause.threshold,
                    # 证据回指「实际发生了什么」：窗口内的他人查房 ＋ 术者超出窗口
                    # 但 48h 内的查房（金标准 S7-007 的 +25h 查房、S7-008 的他人查房）。
                    (op_evidence,)
                    + tuple(_record_evidence(r) for r in candidates)
                    + tuple(
                        _record_evidence(r)
                        for r in rounds
                        if r not in candidates
                        and (r.staff_id or "").strip() == surgeon
                        and op.ended_at < r.occurred_at <= op.ended_at + timedelta(seconds=2 * seconds)
                    ),
                    _base_params(
                        clause,
                        context,
                        {
                            **common,
                            "观察次数": "0",
                            "缺项说明": f"术后 {seconds // 3600} 小时内未见术者本人查房"
                            + (
                                f"（窗口内查房 {len(candidates)} 条，均非术者）"
                                if candidates
                                else "（窗口内无任何查房记录）"
                            ),
                        },
                    ),
                    subject_id=op.operation_no,
                    subject_type="operation",
                    staff_id=surgeon,
                    staff_name=staff_name,
                )
            )
        return results

    # -- CS-R06 / CS-R07 --------------------------------------------------------

    def _consult(
        self, clause: Clause, context: OperatorContext, seconds: int, urgent: bool
    ) -> list[OperatorResult]:
        results: list[OperatorResult] = []
        for record in context.records:
            rtype = _type_of(record)
            if rtype in CONSULT_TYPES:
                pass
            elif rtype.startswith(CONSULT_FAMILY_PREFIX):
                # 会诊申请单等族内非执行形态：拒判，不得当作一次会诊/到位（金标准 S4-016）。
                results.append(
                    self._row(
                        clause,
                        context,
                        record.day,
                        _calendar_workday(context, record.day),
                        VERDICT_PENDING,
                        "E_RECORD_TYPE_REJECTED",
                        None,
                        clause.threshold,
                        (_record_evidence(record),),
                        _base_params(
                            clause,
                            context,
                            {
                                "记录编号": record.record_id,
                                "记录类型": rtype,
                                "缺项": "该类型记录不构成本条款的执行（只有申请栏，未回填会诊意见与到位情况），拒判退回补齐",
                            },
                        ),
                        subject_id=record.record_id,
                        subject_type="record",
                        staff_id=record.staff_id,
                        staff_name=record.staff_name,
                    )
                )
                continue
            else:
                continue

            if urgent:
                if record.is_urgent is not True:
                    # 非急（或未标注）会诊不挂 CS-R06；未标注的由 CS-R07 按普通口径兜底。
                    continue
            elif record.is_urgent is True:
                continue

            start = record.requested_at
            end = record.arrived_at if urgent else record.completed_at
            end_name = "arrived_at（到位时刻）" if urgent else "completed_at（完成时刻）"
            missing_end = "缺到场时刻" if urgent else "缺完成时刻"
            common = {
                "记录编号": record.record_id,
                "时限": _threshold_text(clause.threshold),
                **({"紧急会诊": "是"} if urgent else {}),
            }
            if not urgent and record.is_urgent is None:
                common["提示"] = "紧急程度未标注，按普通会诊 24h 完成口径判定"

            def _pending_row(reason: str, missing: str, evidence_text: str = "") -> OperatorResult:
                return self._row(
                    clause,
                    context,
                    record.day,
                    _calendar_workday(context, record.day),
                    VERDICT_PENDING,
                    reason,
                    None,
                    clause.threshold,
                    (_record_evidence(record, evidence_text) if evidence_text else _record_evidence(record),),
                    _base_params(clause, context, {**common, "缺项": missing}),
                    subject_id=record.record_id,
                    subject_type="record",
                    staff_id=record.staff_id,
                    staff_name=record.staff_name,
                )

            if start is None:
                results.append(_pending_row("E_TIME_FIELD_MISSING", "缺会诊请求发出时刻（requested_at），不得拿其他时间顶替"))
                continue
            if end is None:
                results.append(_pending_row("E_TIME_FIELD_MISSING", f"{missing_end}（{end_name}），时限无从计算"))
                continue
            if urgent:
                if not _minute_precision(record, "requested_at") or not _minute_precision(record, "arrived_at"):
                    results.append(
                        _pending_row("E_MINUTE_PRECISION_MISSING", "急会诊到位时限要求分钟精度，相关时刻只写到小时")
                    )
                    continue
            delta = end - start
            if delta < timedelta(0):
                results.append(_pending_row("E_NEGATIVE_TIME_DELTA", "时间序异常：目标时刻早于请求发出时刻"))
                continue
            minutes = delta.total_seconds()
            if minutes <= seconds:
                results.append(
                    self._row(
                        clause,
                        context,
                        record.day,
                        _calendar_workday(context, record.day),
                        VERDICT_PASS,
                        "",
                        None,
                        clause.threshold,
                        (_record_evidence(record),),
                        _base_params(
                            clause,
                            context,
                            {
                                **common,
                                "实际用时": _format_delta(delta),
                                "阈值": _threshold_text(clause.threshold),
                                "口径": "恰好等于阈值按制度口径判达标",
                            },
                        ),
                        subject_id=record.record_id,
                        subject_type="record",
                        staff_id=record.staff_id,
                        staff_name=record.staff_name,
                    )
                )
            else:
                results.append(
                    self._row(
                        clause,
                        context,
                        record.day,
                        _calendar_workday(context, record.day),
                        VERDICT_FAIL,
                        "E_DEADLINE_EXCEEDED",
                        None,
                        clause.threshold,
                        (_record_evidence(record),),
                        _base_params(
                            clause,
                            context,
                            {**common, "实际用时": _format_delta(delta), "阈值": _threshold_text(clause.threshold)},
                        ),
                        subject_id=record.record_id,
                        subject_type="record",
                        staff_id=record.staff_id,
                        staff_name=record.staff_name,
                    )
                )
        return results

    # -- CS-R09 ------------------------------------------------------------------

    def _rescue_chart(
        self, clause: Clause, context: OperatorContext, seconds: int
    ) -> list[OperatorResult]:
        results: list[OperatorResult] = []
        for record in context.records:
            if not _in_types(record, RESCUE_TYPES):
                continue
            common = {
                "记录编号": record.record_id,
                "时限": _threshold_text(clause.threshold),
            }

            def _pending_row(reason: str, missing: str) -> OperatorResult:
                return self._row(
                    clause,
                    context,
                    record.day,
                    _calendar_workday(context, record.day),
                    VERDICT_PENDING,
                    reason,
                    None,
                    clause.threshold,
                    (_record_evidence(record),),
                    _base_params(clause, context, {**common, "缺项": missing}),
                    subject_id=record.record_id,
                    subject_type="record",
                    staff_id=record.staff_id,
                    staff_name=record.staff_name,
                )

            ended = record.rescue_ended_at
            charted = record.charted_at
            if ended is None:
                results.append(_pending_row("E_TIME_FIELD_MISSING", "缺抢救结束时间（rescue_ended_at），6 小时时限无从算起，不得拿入病历时刻顶替"))
                continue
            if charted is None:
                results.append(_pending_row("E_TIME_FIELD_MISSING", "缺抢救记录入病历时刻（charted_at）"))
                continue
            if not _minute_precision(record, "rescue_ended_at") or not _minute_precision(record, "charted_at"):
                results.append(
                    _pending_row("E_MINUTE_PRECISION_MISSING", "抢救记录要求时间精确到分钟，相关时刻只写到小时（不按整点猜分钟位）")
                )
                continue
            delta = charted - ended
            if delta < timedelta(0):
                results.append(_pending_row("E_NEGATIVE_TIME_DELTA", "时间序异常：入病历时刻早于抢救结束时刻"))
                continue
            if delta.total_seconds() > seconds:
                results.append(
                    self._row(
                        clause,
                        context,
                        record.day,
                        _calendar_workday(context, record.day),
                        VERDICT_FAIL,
                        "E_DEADLINE_EXCEEDED",
                        None,
                        clause.threshold,
                        (_record_evidence(record),),
                        _base_params(
                            clause,
                            context,
                            {**common, "实际用时": _format_delta(delta), "阈值": _threshold_text(clause.threshold)},
                        ),
                        subject_id=record.record_id,
                        subject_type="record",
                        staff_id=record.staff_id,
                        staff_name=record.staff_name,
                    )
                )
                continue
            if not (record.signed_by or "").strip():
                results.append(
                    _pending_row("E_SIGNATURE_MISSING", "缺主持人签名（signed_by 为空）—— 既不能算达标（缺主持人审签），也不能直接算不达标（可能尚未补签）")
                )
                continue
            results.append(
                self._row(
                    clause,
                    context,
                    record.day,
                    _calendar_workday(context, record.day),
                    VERDICT_PASS,
                    "",
                    None,
                    clause.threshold,
                    (_record_evidence(record),),
                    _base_params(
                        clause,
                        context,
                        {
                            **common,
                            "实际用时": _format_delta(delta),
                            "阈值": _threshold_text(clause.threshold),
                            "分钟精度": "是",
                            "主持人签名": "存在",
                        },
                    ),
                    subject_id=record.record_id,
                    subject_type="record",
                    staff_id=record.staff_id,
                    staff_name=record.staff_name,
                )
            )
        return results

    # -- 组装 ----------------------------------------------------------------------

    def _row(
        self,
        clause: Clause,
        context: OperatorContext,
        day: Optional[date],
        is_workday: Optional[bool],
        verdict: str,
        reason_code: str,
        observed_count: Optional[int],
        threshold: Any,
        evidence: tuple[EvidenceRef, ...],
        operator_params: dict,
        subject_id: str,
        subject_type: str,
        staff_id: str,
        staff_name: str,
    ) -> OperatorResult:
        return OperatorResult(
            clause_code=clause.clause_code,
            ward_code=context.ward_code,
            staff_id=staff_id,
            staff_name=staff_name,
            day=day,
            is_workday=is_workday,
            verdict=verdict,
            reason_code=reason_code,
            observed_count=observed_count,
            threshold=threshold,
            evidence=evidence,
            operator_params=operator_params,
            decision_path=PATH_RULE,
            subject_id=subject_id,
            subject_type=subject_type,
        )


def _format_delta(delta: timedelta) -> str:
    total_minutes = int(delta.total_seconds() // 60)
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f"{hours}小时{minutes}分钟"
    if hours:
        return f"{hours}小时"
    return f"{minutes}分钟"


# ---------------------------------------------------------------------------
# 参与人计数算子（CS-R08）
# ---------------------------------------------------------------------------


class ParticipantCountOperator(Operator):
    """疑难病例讨论参与人职称计数：主治及以上 ≥ 目录阈值（min_title 口径）。

    参与人列表缺失 / 为空 → 待人工 E_PARTICIPANTS_MISSING（数据缺口，不猜）；
    参与人职称未登记 → 待人工 E_VALUE_MISSING（缺职称不硬算）。
    """

    name = "participant_count"

    def run(self, clause: Clause, context: OperatorContext) -> list[OperatorResult]:
        results: list[OperatorResult] = []
        min_rank = MIN_TITLE_RANKS.get((clause.min_title or "").strip())
        threshold_ok = _is_int_threshold(clause.threshold)
        for record in context.records:
            if not _in_types(record, DISCUSSION_TYPES):
                continue
            participants = tuple(
                dict.fromkeys(
                    (p or "").strip() for p in (record.participants or ()) if (p or "").strip()
                )
            )
            common = {
                "记录编号": record.record_id,
                "参与人": "、".join(participants) if participants else "（空）",
                "min_title": clause.min_title or "",
            }
            if not participants:
                results.append(
                    self._row(
                        clause, context, record, VERDICT_PENDING, "E_PARTICIPANTS_MISSING", None,
                        {**common, "缺项": "参与人列表缺失或为空，无法计数"},
                    )
                )
                continue
            if not threshold_ok:
                results.append(
                    self._row(
                        clause, context, record, VERDICT_PENDING, "E_THRESHOLD_UNRESOLVED", None,
                        {**common, "缺项": "条款目录未登记阈值，缺阈值不猜"},
                    )
                )
                continue
            if min_rank is None:
                results.append(
                    self._row(
                        clause, context, record, VERDICT_PENDING, "E_VALUE_MISSING", None,
                        {**common, "缺项": f"min_title「{clause.min_title}」不在职称口径映射表内"},
                    )
                )
                continue
            unregistered = [
                p for p in participants if not (record.participant_titles.get(p) or "").strip()
            ]
            if unregistered:
                results.append(
                    self._row(
                        clause, context, record, VERDICT_PENDING, "E_VALUE_MISSING", None,
                        {**common, "缺项": f"参与人职称未登记：{'、'.join(unregistered)}"},
                    )
                )
                continue
            qualified = [
                p
                for p in participants
                if TITLE_RANKS.get((record.participant_titles.get(p) or "").strip(), 0) >= min_rank
            ]
            passed = len(qualified) >= clause.threshold
            results.append(
                self._row(
                    clause,
                    context,
                    record,
                    VERDICT_PASS if passed else VERDICT_FAIL,
                    "" if passed else "E_BELOW_THRESHOLD",
                    len(qualified),
                    {
                        **common,
                        "达标职称人数": str(len(qualified)),
                        "达标职称人员": "、".join(qualified),
                        "阈值": str(clause.threshold),
                        **({} if passed else {"缺项说明": f"主治及以上人数 {len(qualified)} 未达 {clause.threshold}"}),
                    },
                )
            )
        return results

    def _row(
        self,
        clause: Clause,
        context: OperatorContext,
        record: ExecutionRecord,
        verdict: str,
        reason_code: str,
        observed: Optional[int],
        params: dict,
    ) -> OperatorResult:
        return OperatorResult(
            clause_code=clause.clause_code,
            ward_code=record.ward_code,
            staff_id=record.staff_id,
            staff_name=record.staff_name,
            day=record.day,
            is_workday=_calendar_workday(context, record.day),
            verdict=verdict,
            reason_code=reason_code,
            observed_count=observed,
            threshold=clause.threshold,
            evidence=(_record_evidence(record),),
            operator_params=_base_params(clause, context, params),
            decision_path=PATH_RULE,
            subject_id=record.record_id,
            subject_type="record",
        )


# ---------------------------------------------------------------------------
# 要素完整性算子（CS-R12 三件套 / CS-R13 审核签字）
# ---------------------------------------------------------------------------


class ElementCompletenessOperator(Operator):
    """要素完整性算子（通用件 + 签字变体）。

    * **CS-R12 危急值三件套**：要素名集合取目录 threshold（人员 / 时间 / 内容），
      逐项非空判定；**空串与纯空白等同缺失**；三要素齐全 → 达标，缺任一 → 不达标
      （金标准 S5-009「危急值只登记未处置」的期望语义）。时间要素交付了但只到
      小时 → 待人工 E_MINUTE_PRECISION_MISSING（金标准 S5-012）。
    * **CS-R13 抢救主持人审核签字**：电子签名存在（signed_by 非空）∧ 签署人 == 主持人
      → 达标；**无电子签名 → 降级待人工**（spec §4 口径）；签名人与主持人不一致 →
      不达标（金标准 S4-013）。
    """

    name = "element_completeness"

    def run(self, clause: Clause, context: OperatorContext) -> list[OperatorResult]:
        if (clause.clause_code or "").strip() == "CS-R13":
            return self._run_signature(clause, context)
        return self._run_elements(clause, context)

    # -- CS-R12 -----------------------------------------------------------------

    def _run_elements(self, clause: Clause, context: OperatorContext) -> list[OperatorResult]:
        elements = clause.threshold if isinstance(clause.threshold, list) else []
        results: list[OperatorResult] = []
        for record in context.records:
            if not _in_types(record, CRITICAL_TYPES):
                continue
            missing: list[str] = []
            present: list[str] = []
            unknown_element = ""
            for name in elements:
                field_name = ELEMENT_FIELD_MAP.get(str(name).strip())
                if field_name is None:
                    unknown_element = str(name)
                    continue
                value = getattr(record, field_name, None)
                if value is None or (isinstance(value, str) and not value.strip()):
                    missing.append(str(name))
                else:
                    present.append(str(name))
            common = {
                "记录编号": record.record_id,
                "要素": "、".join(str(name) for name in elements),
            }
            if unknown_element:
                results.append(
                    self._row(
                        clause, context, record, VERDICT_PENDING, "E_VALUE_MISSING", None,
                        {**common, "缺项": f"要素「{unknown_element}」不在三件套口径映射表内"},
                    )
                )
                continue
            # 精度缺口优先于缺失判定：交付了但只到小时 → 待人工（S5-012），
            # 不按整点猜；「时间」要素整体缺失才走不达标（S5-009/010）。
            if "时间" in present and not _minute_precision(record, "handled_at"):
                results.append(
                    self._row(
                        clause, context, record, VERDICT_PENDING, "E_MINUTE_PRECISION_MISSING", None,
                        {**common, "缺项": "处置时间只写到小时，无法核实要素是否齐全，待人工补录分钟位"},
                    )
                )
                continue
            if missing:
                results.append(
                    self._row(
                        clause, context, record, VERDICT_FAIL, "E_ELEMENT_MISSING", None,
                        {
                            **common,
                            "缺失要素": "、".join(missing),
                            "缺项": f"三要素不齐（缺：{'、'.join(missing)}）—— 空白与「无」不同，空白即缺失",
                        },
                    )
                )
                continue
            results.append(
                self._row(
                    clause, context, record, VERDICT_PASS, "", None,
                    {**common, "齐全要素": "、".join(present), "口径": "人员/时间/内容三要素齐全 → 可追溯"},
                )
            )
        return results

    # -- CS-R13 -----------------------------------------------------------------

    def _run_signature(self, clause: Clause, context: OperatorContext) -> list[OperatorResult]:
        results: list[OperatorResult] = []
        for record in context.records:
            if not _in_types(record, RESCUE_TYPES):
                continue
            signed = (record.signed_by or "").strip()
            host = (record.host_staff_id or "").strip()
            common = {
                "记录编号": record.record_id,
                "签署人": signed or "（空）",
                "主持人": host or "（未登记）",
            }
            if not signed:
                results.append(
                    self._row(
                        clause, context, record, VERDICT_PENDING, "E_SIGNATURE_MISSING", None,
                        {**common, "缺项": "无电子签名 → 降级待人工（spec §4：主持抢救的人员应当审核并签字）"},
                    )
                )
                continue
            if not host:
                results.append(
                    self._row(
                        clause, context, record, VERDICT_PENDING, "E_VALUE_MISSING", None,
                        {**common, "缺项": "主持人未登记（host_staff_id 为空），无法核对签署一致性"},
                    )
                )
                continue
            if signed != host:
                results.append(
                    self._row(
                        clause, context, record, VERDICT_FAIL, "E_SIGNATURE_MISMATCH", None,
                        {**common, "缺项说明": f"签字人 {signed} 不是主持人 {host}，只检查「有没有签字」会误判"},
                    )
                )
                continue
            results.append(
                self._row(
                    clause, context, record, VERDICT_PASS, "", None,
                    {**common, "口径": "电子签名存在且签署人 == 主持人"},
                )
            )
        return results

    def _row(
        self,
        clause: Clause,
        context: OperatorContext,
        record: ExecutionRecord,
        verdict: str,
        reason_code: str,
        observed: Optional[int],
        params: dict,
    ) -> OperatorResult:
        return OperatorResult(
            clause_code=clause.clause_code,
            ward_code=record.ward_code,
            staff_id=record.staff_id,
            staff_name=record.staff_name,
            day=record.day,
            is_workday=_calendar_workday(context, record.day),
            verdict=verdict,
            reason_code=reason_code,
            observed_count=observed,
            threshold=clause.threshold,
            evidence=(_record_evidence(record),),
            operator_params=_base_params(clause, context, params),
            decision_path=PATH_RULE,
            subject_id=record.record_id,
            subject_type="record",
        )


# ---------------------------------------------------------------------------
# 存在性算子（CS-R10 / CS-R11）
# ---------------------------------------------------------------------------


class ExistenceCheckOperator(Operator):
    """存在性算子（check_id 分派）。

    * ``preop_discussion_present``（CS-R10）：**逐台手术**判定 —— 急诊手术
      （is_emergency=True）**本期豁免**（verdict=本期豁免，不计分子）；非急诊手术
      存在术前讨论记录 ∧ 术者在参与人中 → 达标；缺讨论记录或术者未参加 → 不达标；
      术前讨论数据源整体缺失（能力降级清单）→ 待人工。
    * ``preop_conclusion_recorded``（CS-R11）：**逐条术前讨论记录**判定 —— 含结论段
      （has_conclusion）∧ 已归档入病历（in_chart）→ 达标；明确缺任一项 → 不达标
      （金标准 S5-008）；字段未交付 → 待人工。
    """

    name = "existence_check"

    def run(self, clause: Clause, context: OperatorContext) -> list[OperatorResult]:
        check_id = (clause.check_id or "").strip()
        if check_id == "preop_discussion_present":
            return self._preop_present(clause, context)
        if check_id == "preop_conclusion_recorded":
            return self._preop_conclusion(clause, context)
        from core_system_check.errors import IngestError

        raise IngestError(
            "E_PARAM_MISSING", f"{clause.clause_code} 的 check_id「{check_id}」不是已登记的存在性口径"
        )

    # -- CS-R10 ------------------------------------------------------------------

    def _preop_present(self, clause: Clause, context: OperatorContext) -> list[OperatorResult]:
        discussion_records = [r for r in context.records if _in_types(r, PREOP_TYPES)]
        by_operation: dict[str, ExecutionRecord] = {}
        for record in discussion_records:
            op_no = (record.operation_no or "").strip()
            if op_no and op_no not in by_operation:
                by_operation[op_no] = record
        degraded = self._degraded(context, clause.clause_code)
        results: list[OperatorResult] = []
        for op in sorted(context.operations, key=lambda o: o.operation_no):
            surgeon = (op.staff_id or "").strip()
            op_evidence = EvidenceRef(
                op.source_file or context.ward_code,
                op.source_line,
                (
                    f"手术：{op.operation_no} 术者 {surgeon} "
                    f"{op.started_at:%Y-%m-%d %H:%M}–{op.ended_at:%Y-%m-%d %H:%M} "
                    f"急诊={'是' if op.is_emergency else '否'}"
                ),
                op.operation_no,
            )
            common = {"手术编号": op.operation_no, "术者": surgeon}

            if op.is_emergency:
                # 急诊手术本期豁免（制度八、（二）1 明文排除），不计达成率分子。
                results.append(
                    OperatorResult(
                        clause_code=clause.clause_code,
                        ward_code=context.ward_code,
                        staff_id=surgeon,
                        staff_name=_slot_staff_name(context.slots, context.ward_code, surgeon),
                        day=op.started_at.date(),
                        is_workday=_calendar_workday(context, op.started_at.date()),
                        verdict=VERDICT_EXEMPT,
                        reason_code="",
                        observed_count=None,
                        threshold=clause.threshold,
                        evidence=(op_evidence,),
                        operator_params=_base_params(
                            clause,
                            context,
                            {**common, "豁免依据": "除以紧急抢救生命为目的的急诊手术外……（制度八、（二）1）"},
                        ),
                        decision_path=PATH_RULE,
                        subject_id=op.operation_no,
                        subject_type="operation",
                    )
                )
                continue

            discussion = by_operation.get(op.operation_no)
            if discussion is not None:
                if surgeon in tuple((p or "").strip() for p in (discussion.participants or ())):
                    results.append(
                        self._op_row(
                            clause, context, op, VERDICT_PASS, "", None,
                            {**common, "术前讨论记录": discussion.record_id, "术者参加": "是"},
                            (_record_evidence(discussion), op_evidence),
                        )
                    )
                else:
                    results.append(
                        self._op_row(
                            clause, context, op, VERDICT_FAIL, "E_SURGEON_NOT_PARTICIPATED", None,
                            {
                                **common,
                                "术前讨论记录": discussion.record_id,
                                "参与人": "、".join(discussion.participants or ()),
                                "缺项说明": "术者本人未参加术前讨论（只查「有没有讨论记录」会误判）",
                            },
                            (_record_evidence(discussion), op_evidence),
                        )
                    )
                continue

            # 无对应术前讨论记录：区分「数据源缺失」与「确实未讨论」。
            if degraded or not discussion_records:
                results.append(
                    self._op_row(
                        clause, context, op, VERDICT_PENDING, "E_CAPABILITY_MISSING", None,
                        {
                            **common,
                            "缺项": "术前讨论数据源整体缺失（能力降级清单或批次内无任何术前讨论记录），无法区分「未讨论」与「未交付」",
                        },
                        (op_evidence,),
                    )
                )
            else:
                results.append(
                    self._op_row(
                        clause, context, op, VERDICT_FAIL, "E_PREOP_DISCUSSION_MISSING", None,
                        {
                            **common,
                            "缺项说明": f"手术台账有该台手术，但未见操作编号 {op.operation_no} 对应的术前讨论记录",
                        },
                        (op_evidence,),
                    )
                )
        return results

    @staticmethod
    def _degraded(context: OperatorContext, clause_code: str) -> bool:
        degradation = context.degradation
        if degradation is None:
            return False
        try:
            return clause_code in degradation.affected_clauses()
        except AttributeError:  # pragma: no cover - 防御
            return False

    # -- CS-R11 ------------------------------------------------------------------

    def _preop_conclusion(self, clause: Clause, context: OperatorContext) -> list[OperatorResult]:
        results: list[OperatorResult] = []
        for record in context.records:
            if not _in_types(record, PREOP_TYPES):
                continue
            has_conclusion = record.has_conclusion
            in_chart = record.in_chart
            common = {
                "记录编号": record.record_id,
                "结论段": "未交付" if has_conclusion is None else ("有" if has_conclusion else "无"),
                "归档入病历": "未交付" if in_chart is None else ("是" if in_chart else "否"),
            }
            if has_conclusion is None or in_chart is None:
                results.append(
                    self._record_row(
                        clause, context, record, VERDICT_PENDING, "E_VALUE_MISSING", None,
                        {**common, "缺项": "结论段 / 归档标记未交付，缺字段不猜"},
                    )
                )
                continue
            if not has_conclusion or not in_chart:
                missing = []
                if not has_conclusion:
                    missing.append("结论段")
                if not in_chart:
                    missing.append("归档入病历")
                results.append(
                    self._record_row(
                        clause, context, record, VERDICT_FAIL, "E_ELEMENT_MISSING", None,
                        {
                            **common,
                            "缺失要素": "、".join(missing),
                            "缺项说明": "术前讨论的结论应当记入病历（制度八、（二）4）—— 只检查「有没有讨论记录」会误判",
                        },
                    )
                )
                continue
            results.append(
                self._record_row(
                    clause, context, record, VERDICT_PASS, "", None,
                    {**common, "口径": "结论段已记入病历且已归档"},
                )
            )
        return results

    def _op_row(
        self,
        clause: Clause,
        context: OperatorContext,
        op: OperationEvent,
        verdict: str,
        reason_code: str,
        observed: Optional[int],
        params: dict,
        evidence: tuple[EvidenceRef, ...],
    ) -> OperatorResult:
        surgeon = (op.staff_id or "").strip()
        return OperatorResult(
            clause_code=clause.clause_code,
            ward_code=context.ward_code,
            staff_id=surgeon,
            staff_name=_slot_staff_name(context.slots, context.ward_code, surgeon),
            day=op.started_at.date(),
            is_workday=_calendar_workday(context, op.started_at.date()),
            verdict=verdict,
            reason_code=reason_code,
            observed_count=observed,
            threshold=clause.threshold,
            evidence=evidence,
            operator_params=_base_params(clause, context, params),
            decision_path=PATH_RULE,
            subject_id=op.operation_no,
            subject_type="operation",
        )

    def _record_row(
        self,
        clause: Clause,
        context: OperatorContext,
        record: ExecutionRecord,
        verdict: str,
        reason_code: str,
        observed: Optional[int],
        params: dict,
    ) -> OperatorResult:
        return OperatorResult(
            clause_code=clause.clause_code,
            ward_code=record.ward_code,
            staff_id=record.staff_id,
            staff_name=record.staff_name,
            day=record.day,
            is_workday=_calendar_workday(context, record.day),
            verdict=verdict,
            reason_code=reason_code,
            observed_count=observed,
            threshold=clause.threshold,
            evidence=(_record_evidence(record),),
            operator_params=_base_params(clause, context, params),
            decision_path=PATH_RULE,
            subject_id=record.record_id,
            subject_type="record",
        )


# ---------------------------------------------------------------------------
# 语义算子接口（CS-R14）—— 判定器由流水线注入，算子层不 import semantics/
# ---------------------------------------------------------------------------


class SemanticOperator(Operator):
    """语义算子（CS-R14）：接口留位，实现注入。

    语义判定「这次记录算不算一次符合制度定义的行为」必须由模型读上下文
    （spec §9），算子层**只定义调用协议**：

        judge(clause, record, context) -> {verdict, reason_code?, evidence_span?, confidence?}

    * 未注入判定器（``context.semantic_judge is None``）→ 续跑至汇总并打降级标记，
      本算子对范围内每条记录出待人工 E_SEMANTIC_UNAVAILABLE；
    * 判定器输出的 verdict 不在「达标/不达标/待人工」之内 → 该条待人工
      E_SEMANTIC_INVALID_OUTPUT（schema 不符即拒收，不猜不补全）；
    * 模型结论永不自动推进批次状态（确认闸在写回层，不在本算子）。
    """

    name = "semantic"

    def run(self, clause: Clause, context: OperatorContext) -> list[OperatorResult]:
        results: list[OperatorResult] = []
        for record in context.records:
            if context.semantic_judge is None:
                verdict = VERDICT_PENDING
                reason_code = "E_SEMANTIC_UNAVAILABLE"
                params = {
                    "记录编号": record.record_id,
                    "记录类型": _type_of(record),
                    "缺项": "语义通道未配置或不可达，CS-R14 整体降级为待人工（降级批）",
                }
            else:
                outcome = context.semantic_judge(clause, record, context)
                verdict_value, reason_value, span, confidence = self._read_outcome(outcome)
                if verdict_value in (VERDICT_PASS, VERDICT_FAIL, VERDICT_PENDING):
                    verdict = verdict_value
                    reason_code = reason_value
                    params = {
                        "记录编号": record.record_id,
                        "记录类型": _type_of(record),
                        "语义结论依据": span,
                        "置信度": confidence,
                    }
                else:
                    verdict = VERDICT_PENDING
                    reason_code = "E_SEMANTIC_INVALID_OUTPUT"
                    params = {
                        "记录编号": record.record_id,
                        "缺项": f"语义判定输出不合规：verdict={verdict_value!r} 不在允许枚举之内",
                    }
            results.append(
                OperatorResult(
                    clause_code=clause.clause_code,
                    ward_code=record.ward_code,
                    staff_id=record.staff_id,
                    staff_name=record.staff_name,
                    day=record.day,
                    is_workday=_calendar_workday(context, record.day),
                    verdict=verdict,
                    reason_code=reason_code,
                    observed_count=None,
                    threshold=clause.threshold,
                    evidence=(_record_evidence(record),),
                    operator_params=_base_params(clause, context, params),
                    decision_path=PATH_SEMANTIC,
                    subject_id=record.record_id,
                    subject_type="record",
                )
            )
        return results

    @staticmethod
    def _read_outcome(outcome: Any) -> tuple[Any, str, str, Any]:
        """读取判定器输出（dict 或带属性的对象），不合规字段原样带回。"""
        if isinstance(outcome, dict):
            return (
                outcome.get("verdict"),
                str(outcome.get("reason_code", "") or ""),
                str(outcome.get("evidence_span", "") or ""),
                outcome.get("confidence"),
            )
        return (
            getattr(outcome, "verdict", None),
            str(getattr(outcome, "reason_code", "") or ""),
            str(getattr(outcome, "evidence_span", "") or ""),
            getattr(outcome, "confidence", None),
        )


# ---------------------------------------------------------------------------
# 注册表与执行入口
# ---------------------------------------------------------------------------

#: 算子注册表：条款目录的 operator 字段按名字取算子（七族齐备，semantic 为注入接口）。
OPERATORS: dict[str, Operator] = {
    DailyFrequencyOperator.name: DailyFrequencyOperator(),
    WeeklyLevelFrequencyOperator.name: WeeklyLevelFrequencyOperator(),
    DeadlineOperator.name: DeadlineOperator(),
    ParticipantCountOperator.name: ParticipantCountOperator(),
    ElementCompletenessOperator.name: ElementCompletenessOperator(),
    ExistenceCheckOperator.name: ExistenceCheckOperator(),
    SemanticOperator.name: SemanticOperator(),
}


def run_operator(clause: Clause, context: OperatorContext) -> list[OperatorResult]:
    """按条款声明的算子执行判定。算子未注册时报 ``E_OPERATOR_UNREGISTERED``。

    任务 27 起入参统一为 :class:`OperatorContext`（记录 + 排班 + 手术 + 日历 +
    能力降级清单 + 口径版本）；出参为 :class:`OperatorResult` 列表，
    不可判定以 ``verdict=待人工 + reason_code + 缺项说明`` 表达。
    """
    from core_system_check.errors import IngestError

    operator = OPERATORS.get(clause.operator)
    if operator is None:
        raise IngestError(
            "E_OPERATOR_UNREGISTERED",
            f"{clause.clause_code} 引用了未注册的判定算子「{clause.operator}」",
        )
    return operator.run(clause, context)
