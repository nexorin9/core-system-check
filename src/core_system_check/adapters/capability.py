"""任务 25：列级能力探测——缺列 / 缺精度时相关条款判不可判定。

每个取数形态报告**实际可用**的列 / 字段 / 时间精度（:class:`CapabilityReport`），
条款目录的 ``needs`` 词表（duty_roster / is_workday / staff_level /
minute_precision / operation_event / semantic_channel）经静态映射表对到能力上；
能力缺失 → 依赖该能力的条款**整体**标「不可判定」（verdict=待人工，
reason_code=``E_CAPABILITY_MISSING``）并计入待人工，其他条款照常判定。

铁律：**缺列绝不填默认值** —— 本模块只报告缺失、绝不伪造取值；判定层拿到
降级清单后把相关条款转待人工，而不是猜一个级别或一个时间精度。
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence

from core_system_check.adapters.base import DutySlot, ExecutionRecord, OperationEvent
from core_system_check.errors import IngestError

# E_CAPABILITY_MISSING 登记在统一错误码基础表（errors.py ERROR_CODES），
# 随基础表全局可用；本模块不再重复登记。

#: 能力词表（与条款目录 needs 字段一致）
CAPABILITY_NEEDS: tuple[str, ...] = (
    "duty_roster",
    "is_workday",
    "staff_level",
    "minute_precision",
    "operation_event",
    "semantic_channel",
)

#: 条款 → 所需能力的静态映射表（与 catalog needs 词表对齐；目录扩写到 14 条款后
#: 未列入本表的条款直接消费其 needs 字段）。
CLAUSE_REQUIRED_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "CS-R01": ("duty_roster", "is_workday"),
    "CS-R02": ("duty_roster", "is_workday"),
    "CS-R03": ("staff_level", "is_workday"),
    "CS-R04": ("staff_level", "is_workday"),
    "CS-R05": ("operation_event",),
    "CS-R09": ("minute_precision",),
    "CS-R14": ("semantic_channel",),
}

#: 文件投递两种模板的期望列（探测缺列用；只报告，不填默认）
RECORD_EXPECTED_COLUMNS: tuple[str, ...] = (
    "record_id",
    "ward_code",
    "occurred_at",
    "inpatient_no",
    "record_type",
    "staff_id",
    "staff_name",
    "staff_title",
    "text",
)
ROSTER_EXPECTED_COLUMNS: tuple[str, ...] = (
    "ward_code",
    "day",
    "staff_id",
    "staff_name",
    "staff_title",
    "staff_level",
    "is_workday",
    "shift",
)

#: 时间精度等级（从高到低）
_PRECISION_ORDER = {"minute": 3, "hour": 2, "day": 1, "unknown": 0}


@dataclass(frozen=True)
class CapabilityReport:
    """一个取数形态实际可用的能力。"""

    source: str = ""
    #: 实际可用的内部字段名（表头 / 响应 / 视图里真实存在的列）
    has_columns: tuple[str, ...] = ()
    #: 期望但缺失的列（只报告，绝不填默认值）
    missing_columns: tuple[str, ...] = ()
    #: minute / hour / day / unknown
    time_precision: str = "unknown"
    #: 来源文件清单
    sources: tuple[str, ...] = ()
    #: 非列能力：duty_roster / operation_event / semantic_channel 等
    features: frozenset[str] = frozenset()


def merge_reports(*reports: CapabilityReport) -> CapabilityReport:
    """合并多来源能力报告（列与特征取并集；时间精度取最保守）。"""
    has_columns = sorted({c for r in reports for c in r.has_columns})
    missing = sorted({c for r in reports for c in r.missing_columns} - set(has_columns))
    sources = tuple(dict.fromkeys(s for r in reports for s in r.sources))
    features = frozenset().union(*(r.features for r in reports)) if reports else frozenset()
    known = [r.time_precision for r in reports if r.time_precision != "unknown"]
    if not known:
        time_precision = "unknown"
    elif all(p == "minute" for p in known):
        time_precision = "minute"
    else:
        time_precision = "hour"
    return CapabilityReport(
        source=",".join(r.source for r in reports if r.source),
        has_columns=tuple(has_columns),
        missing_columns=tuple(missing),
        time_precision=time_precision,
        sources=sources,
        features=features,
    )


def _precision_of_records(records: Sequence[ExecutionRecord]) -> str:
    """记录集的时间精度：全部到分钟才记 minute，否则保守记 hour。"""
    if not records:
        return "unknown"
    return "minute" if all(r.minute_precision for r in records) else "hour"


# ---------------------------------------------------------------------------
# 各形态的 probe 实现
# ---------------------------------------------------------------------------


def probe_file(path: str | pathlib.Path) -> CapabilityReport:
    """file_drop 探测：从表头推断可用列，从数据行推断时间精度。"""
    from core_system_check.adapters import file_drop as fd

    p = pathlib.Path(path)
    if not p.exists():
        raise IngestError("E_FILE_NOT_FOUND", str(p))
    raw_rows, _encoding, _total = (
        fd._read_xlsx_rows(p) if p.suffix.lower() == ".xlsx" else fd._read_csv_rows(p)
    )
    reports: list[CapabilityReport] = []

    # 执行记录模板？
    try:
        _header_index, mapping = fd._find_header(
            raw_rows, fd.RECORD_COLUMN_ALIASES, fd.RECORD_REQUIRED
        )
        parsed = fd.read_records(p)
        has = tuple(sorted(mapping.keys()))
        missing = tuple(sorted(set(RECORD_EXPECTED_COLUMNS) - set(has)))
        reports.append(
            CapabilityReport(
                source=str(p),
                has_columns=has,
                missing_columns=missing,
                time_precision=_precision_of_records(parsed.records),
                sources=(str(p),),
            )
        )
    except IngestError:
        pass

    # 排班表模板？
    try:
        _header_index, mapping = fd._find_header(
            raw_rows, fd.ROSTER_COLUMN_ALIASES, fd.ROSTER_REQUIRED
        )
        has = tuple(sorted(mapping.keys()))
        missing = tuple(sorted(set(ROSTER_EXPECTED_COLUMNS) - set(has)))
        reports.append(
            CapabilityReport(
                source=str(p),
                has_columns=has,
                missing_columns=missing,
                time_precision="unknown",
                sources=(str(p),),
                features=frozenset({"duty_roster"}),
            )
        )
    except IngestError:
        pass

    if not reports:
        raise IngestError(
            "E_NO_HEADER", f"{p} 既无执行记录表头也无排班表头，无法探测能力"
        )
    return merge_reports(*reports) if len(reports) > 1 else reports[0]


def probe_records(records: Sequence[ExecutionRecord], source: str = "") -> CapabilityReport:
    """EMR / 通用记录探测：时间精度来自记录，列能力以内部结构为准。"""
    has = tuple(f for f in ExecutionRecord.__dataclass_fields__ if f not in ("source_file", "source_line"))
    return CapabilityReport(
        source=source,
        has_columns=has,
        time_precision=_precision_of_records(records),
        sources=(source,) if source else (),
    )


def probe_slots(slots: Sequence[DutySlot], source: str = "") -> CapabilityReport:
    """HIS 排班视图探测：级别 / 工作日列是否随数据交付。"""
    has = tuple(f for f in DutySlot.__dataclass_fields__ if f not in ("source_file", "source_line"))
    return CapabilityReport(
        source=source,
        has_columns=has,
        time_precision="unknown",
        sources=(source,) if source else (),
        features=frozenset({"duty_roster"}),
    )


def probe_operations(operations: Sequence[OperationEvent], source: str = "") -> CapabilityReport:
    """HIS 手术视图探测：operation_event 能力 + 起止时间精度。"""
    precisions = [o.minute_precision for o in operations]
    if not precisions:
        time_precision = "unknown"
    elif all(precisions):
        time_precision = "minute"
    else:
        time_precision = "hour"
    has = tuple(f for f in OperationEvent.__dataclass_fields__ if f not in ("source_file", "source_line"))
    return CapabilityReport(
        source=source,
        has_columns=has,
        time_precision=time_precision,
        sources=(source,) if source else (),
        features=frozenset({"operation_event"}),
    )


# ---------------------------------------------------------------------------
# 条款降级
# ---------------------------------------------------------------------------


def clause_requirements(clause) -> tuple[str, ...]:
    """条款所需能力：静态映射表优先，未列入的条款消费目录 needs 字段。"""
    static = CLAUSE_REQUIRED_CAPABILITIES.get(clause.clause_code)
    if static is not None:
        return static
    return tuple(clause.needs)


def capability_satisfied(need: str, report: CapabilityReport) -> bool:
    """单个能力需求是否被满足。词表外的 need 一律视为不满足（保守降级）。"""
    if need == "minute_precision":
        return report.time_precision == "minute"
    if need in ("duty_roster", "operation_event", "semantic_channel"):
        return need in report.features
    # 列级需求（staff_level / is_workday 等）
    return need in report.has_columns


@dataclass
class ClauseDegradation:
    """一条被降级的条款：整体不可判定 → 待人工。"""

    clause_code: str
    missing: tuple[str, ...]
    reason_code: str = "E_CAPABILITY_MISSING"
    verdict: str = "待人工"


@dataclass
class DegradationResult:
    """批次能力降级结果：partial_failure 标记 + 受影响条款清单。"""

    degraded: tuple[ClauseDegradation, ...] = ()
    undegraded: tuple[str, ...] = ()

    @property
    def partial_failure(self) -> bool:
        return bool(self.degraded)

    def affected_clauses(self) -> tuple[str, ...]:
        return tuple(item.clause_code for item in self.degraded)

    def summary(self) -> dict:
        return {
            "partial_failure": self.partial_failure,
            "affected_clauses": list(self.affected_clauses()),
            "undegraded": list(self.undegraded),
            "degraded_detail": [
                {"clause_code": d.clause_code, "missing": list(d.missing), "reason_code": d.reason_code}
                for d in self.degraded
            ],
        }


def degrade_clauses(catalog, report: CapabilityReport) -> DegradationResult:
    """能力缺失 → 依赖该能力的条款整体标不可判定；其他条款照常判定。"""
    degraded: list[ClauseDegradation] = []
    undegraded: list[str] = []
    for clause in catalog.clauses:
        required = clause_requirements(clause)
        missing = tuple(need for need in required if not capability_satisfied(need, report))
        if missing:
            degraded.append(ClauseDegradation(clause_code=clause.clause_code, missing=missing))
        else:
            undegraded.append(clause.clause_code)
    return DegradationResult(degraded=tuple(degraded), undegraded=tuple(undegraded))