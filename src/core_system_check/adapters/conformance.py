"""任务 26：三路一致性（conformance）——同一份数据走三条取数路，逐字段比对。

统一加载三路 adapter（file_drop / emr_api / his_db），按对齐键聚合：

* 执行记录 → ``record_id``
* 排班槽位 → ``(ward_code, day, shift)``
* 手术事件 → ``operation_no``

差异输出**字段名 + 各形态取值 + 来源形态**，不得只报「不相等」。
来源标识（source_file / source_line）单独比对，不算字段差异——三路对同一行
数据天然有不同的物理行号语义（csv 物理行 / 响应行序 / 视图行序），如实呈现。

某一路不提供某类数据时（如 EMR 无排班、HIS 无执行记录），记入
``asymmetries``（E_SOURCE_UNSUPPORTED），**不伪造**、不算差异。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from core_system_check.adapters.base import (
    KIND_DUTY_SLOTS,
    KIND_OPERATIONS,
    KIND_RECORDS,
    DutySlot,
    ExecutionRecord,
    OperationEvent,
    RowError,
)

#: 各实体 kinds 的对齐键
ALIGNMENT_KEYS: dict[str, tuple[str, ...]] = {
    KIND_RECORDS: ("record_id",),
    KIND_DUTY_SLOTS: ("ward_code", "day", "shift"),
    KIND_OPERATIONS: ("operation_no",),
}

#: 逐字段比对时排除的来源标识字段（单独呈现）
SOURCE_IDENTITY_FIELDS = ("source_file", "source_line")


def _key_of(item: Any, kind: str) -> str:
    parts = []
    for name in ALIGNMENT_KEYS[kind]:
        value = getattr(item, name)
        if name == "day":
            value = value.isoformat()
        parts.append(str(value))
    return "|".join(parts)


def _comparable_fields(kind: str) -> tuple[str, ...]:
    cls = {KIND_RECORDS: ExecutionRecord, KIND_DUTY_SLOTS: DutySlot, KIND_OPERATIONS: OperationEvent}[kind]
    return tuple(
        name for name in cls.__dataclass_fields__ if name not in SOURCE_IDENTITY_FIELDS
    )


@dataclass
class RouteSample:
    """一路 adapter 的取数产物。"""

    route: str
    records: list[ExecutionRecord] = field(default_factory=list)
    duty_slots: list[DutySlot] = field(default_factory=list)
    operations: list[OperationEvent] = field(default_factory=list)
    errors: list[RowError] = field(default_factory=list)
    #: 该路明确不提供（E_SOURCE_UNSUPPORTED）的数据种类
    unsupported_kinds: tuple[str, ...] = ()


@dataclass
class FieldDifference:
    """一条字段级差异：字段名 + 各形态取值 + 来源形态。"""

    entity: str
    key: str
    member_route: str  # 该差异涉及的来源形态清单（渲染用）
    field: str
    values: dict[str, Any]  # route -> 取值（缺该记录的 route 为 "<无此记录>"）
    absent_routes: tuple[str, ...] = ()

    def render(self) -> str:
        value_text = "；".join(f"{route}={value!r}" for route, value in self.values.items())
        absent = f"（缺失形态：{'、'.join(self.absent_routes)}）" if self.absent_routes else ""
        return f"[{self.entity}] 键 {self.key} 字段 {self.field} 不一致：{value_text}{absent}"


@dataclass
class BadRowEntry:
    """一路报出的坏行（行号语义随形态不同，如实呈现）。"""

    route: str
    line_no: int
    code: str
    detail: str
    raw: str


@dataclass
class ConformanceReport:
    """三路一致性比对报告。"""

    route_samples: dict[str, RouteSample] = field(default_factory=dict)
    differences: list[FieldDifference] = field(default_factory=list)
    #: 形态不对称：某路不提供某类数据（route, kind）
    asymmetries: list[tuple[str, str]] = field(default_factory=list)
    bad_rows: dict[str, list[BadRowEntry]] = field(default_factory=dict)

    @property
    def consistent(self) -> bool:
        return not self.differences

    def summary(self) -> dict:
        return {
            "routes": sorted(self.route_samples.keys()),
            "consistent": self.consistent,
            "difference_count": len(self.differences),
            "differences": [d.render() for d in self.differences],
            "asymmetries": [f"{route}:{kind}" for route, kind in self.asymmetries],
            "bad_rows": {
                route: [
                    {"line_no": e.line_no, "code": e.code, "detail": e.detail, "raw": e.raw[:80]}
                    for e in entries
                ]
                for route, entries in self.bad_rows.items()
            },
        }


def collect_route(
    adapter,
    route_name: str,
    ward_code: str,
    period: str,
    period_start: Optional[datetime] = None,
    period_end: Optional[datetime] = None,
) -> RouteSample:
    """调用一路 adapter 的三个协议方法，聚合为 RouteSample。"""
    sample = RouteSample(route=route_name)
    start = period_start or datetime(2000, 1, 1)
    end = period_end or datetime(2100, 1, 1)

    for kind, result in (
        (KIND_RECORDS, adapter.fetch_records(ward_code, period)),
        (KIND_DUTY_SLOTS, adapter.fetch_duty_slots(ward_code, period)),
        (KIND_OPERATIONS, adapter.fetch_operations(start, end)),
    ):
        row_errors = list(result.errors)
        data = list(result.data)
        if not data and row_errors and all(e.code == "E_SOURCE_UNSUPPORTED" for e in row_errors):
            sample.unsupported_kinds += (kind,)
            continue
        if kind == KIND_RECORDS:
            sample.records = data
        elif kind == KIND_DUTY_SLOTS:
            sample.duty_slots = data
        else:
            sample.operations = data
        sample.errors.extend(row_errors)
    return sample


def _compare_kind(kind: str, samples: dict[str, RouteSample]) -> list[FieldDifference]:
    """对一个实体种类做跨路逐字段比对。"""
    providers = {
        route: sample
        for route, sample in samples.items()
        if kind not in sample.unsupported_kinds
    }
    if len(providers) < 2:
        return []  # 只有一路（或零路）提供 → 无跨路差异可比（不对称另行记录）

    keyed: dict[str, dict[str, Any]] = {}
    for route, sample in providers.items():
        items = {KIND_RECORDS: sample.records, KIND_DUTY_SLOTS: sample.duty_slots, KIND_OPERATIONS: sample.operations}[kind]
        for item in items:
            keyed.setdefault(_key_of(item, kind), {})[route] = item

    differences: list[FieldDifference] = []
    fields = _comparable_fields(kind)
    for key, per_route in sorted(keyed.items()):
        absent = tuple(sorted(set(providers) - set(per_route)))
        for field_name in fields:
            values = {
                route: getattr(item, field_name) for route, item in sorted(per_route.items())
            }
            if len(set(map(repr, values.values()))) > 1:
                differences.append(
                    FieldDifference(
                        entity=kind,
                        key=key,
                        member_route="、".join(sorted(per_route)),
                        field=field_name,
                        values=values,
                        absent_routes=absent,
                    )
                )
    return differences


def check_conformance(
    adapters: dict[str, Any],
    ward_code: str,
    period: str,
    period_start: Optional[datetime] = None,
    period_end: Optional[datetime] = None,
) -> ConformanceReport:
    """加载三路 adapter 并产出一致性报告。"""
    samples = {
        route: collect_route(adapter, route, ward_code, period, period_start, period_end)
        for route, adapter in adapters.items()
    }
    report = ConformanceReport(route_samples=samples)
    for kind in (KIND_RECORDS, KIND_DUTY_SLOTS, KIND_OPERATIONS):
        report.differences.extend(_compare_kind(kind, samples))
    for route, sample in samples.items():
        report.asymmetries.extend((route, kind) for kind in sample.unsupported_kinds)
        report.bad_rows[route] = [
            BadRowEntry(route=route, line_no=e.line_no, code=e.code, detail=e.detail, raw=e.raw)
            for e in sample.errors
        ]
    return report