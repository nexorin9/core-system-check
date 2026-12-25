"""跨源合并：冲突拒判，不择一（任务 31 · M-C 判定内核）。

多来源（EMR 正式接口 / 文件投递 / HIS 视图）对**同一记录编号**可能给出不同说法。
合并规则写死（spec §4 CS-R16 / §5 权威数据源维度）：

* 按 ``record_id`` 合并，**接口为准、文件补缺**：接口侧有值以接口为准；接口侧
  为空（None / 空串 / 空列表）而文件侧有值 → 用文件侧补上；
* **逐字段比较并保留来源标记**：每条合并记录知道每个字段来自哪一路
  （:attr:`MergedRecord.field_sources`）；
* **冲突拒判**：同字段两侧都有值且取值不同 → 该记录标「口径冲突」
  （reason_code ``E_SOURCE_CONFLICT``）并**拒判进冲突清单** —— 不择一、
  不静默取一边（金标准 S3-012 / S7-003：同编号两条内容不一致，交质控员核对）；
* **同来源重复编号**：内容完全一致 → 合并为一条（同一事件的重复投递，计次不重复）；
  内容不一致 → 同样按口径冲突拒判；
* **跨科室代管检测**：记录 staff_id 与该病区排班不匹配（排班表里该日无此工号）
  且**有正面证据**表明该工号登记在其他病区（同义词表 / 本批排班的其他病区）→
  标「实体冲突」（``E_CROSS_WARD_PROXY``）并拒判（金标准 S2-011）。
  注意：仅「该日无排班」不必然判代管 —— 也可能只是排班缺口，由日频次算子按
  ``E_ROSTER_MISSING`` 待人工，不在合并层抢判。

合并是纯函数：同输入两次合并结果一致（幂等，由 tests/test_merge.py 断言）。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Optional, Sequence

from core_system_check.adapters.base import DutySlot, ExecutionRecord
from core_system_check.adapters.binding import SynonymTable
from core_system_check.engine.reasons import (  # noqa: F401  （导入即登记引擎自有原因码）
    E_CROSS_WARD_PROXY,
    E_SOURCE_CONFLICT,
)

#: 跨源合并键。
MERGE_KEY = "record_id"

#: 逐字段比较的取值字段（source_file / source_line 是物理行标识，两路天然不同，不参与比较）。
COMPARED_FIELDS: tuple[str, ...] = tuple(
    name for name in ExecutionRecord.__dataclass_fields__ if name not in ("source_file", "source_line")
)

#: 来源标记。
SOURCE_INTERFACE = "接口"
SOURCE_FILE = "文件"
SOURCE_DEDUP = "同来源去重"


def _is_empty(value: Any) -> bool:
    """「文件补缺」口径的空值：None / 空白串 / 空容器。布尔 False 不是空（是值）。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (tuple, list, dict, frozenset, set)):
        return len(value) == 0
    return False


def _norm_for_compare(value: Any) -> Any:
    """比较归一：list/tuple 与 dict 的表示差异不算冲突。"""
    if isinstance(value, list):
        return tuple(value)
    if isinstance(value, dict):
        return tuple(sorted(value.items()))
    if isinstance(value, (set, frozenset)):
        return tuple(sorted(value))
    return value


def _values_equal(left: Any, right: Any) -> bool:
    return _norm_for_compare(left) == _norm_for_compare(right)


# ---------------------------------------------------------------------------
# 合并产物结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldConflict:
    """一个字段级冲突：记录编号 + 字段名 + 两侧取值。"""

    record_id: str
    field_name: str
    left_value: Any
    right_value: Any
    left_source: str = SOURCE_INTERFACE
    right_source: str = SOURCE_FILE

    def describe(self) -> str:
        return (
            f"字段「{self.field_name}」：{self.left_source}={self.left_value!r} ≠ "
            f"{self.right_source}={self.right_value!r}"
        )


@dataclass(frozen=True)
class RecordConflict:
    """一条因口径冲突被拒判的记录（进冲突清单，不择一）。"""

    record_id: str
    conflicts: tuple[FieldConflict, ...]
    reason_code: str = E_SOURCE_CONFLICT
    detail: str = ""
    #: 冲突两侧的原记录（供冲突清单展示与人工核对）。
    left_record: Optional[ExecutionRecord] = None
    right_record: Optional[ExecutionRecord] = None

    def describe(self) -> str:
        lines = "；".join(item.describe() for item in self.conflicts)
        return f"记录 {self.record_id} 口径冲突（{lines}）"


@dataclass
class MergedRecord:
    """一条合并成功的记录：归一后的记录 + 逐字段来源标记。"""

    record: ExecutionRecord
    #: {字段名: 来源路}—— 该记录的每个字段来自哪一路。
    field_sources: dict[str, str] = field(default_factory=dict)
    #: 该记录出现过的来源路（保序去重）。
    origins: tuple[str, ...] = ()

    @property
    def record_id(self) -> str:
        return self.record.record_id


@dataclass
class MergeResult:
    """一次合并的完整产物。"""

    merged: list[MergedRecord] = field(default_factory=list)
    conflicts: list[RecordConflict] = field(default_factory=list)
    #: 同来源内容完全一致的重复记录合并条数（计次不重复）。
    deduped: int = 0

    @property
    def clean_records(self) -> list[ExecutionRecord]:
        """可进判定节点的记录（冲突记录已被拒判，不在其中）。"""
        return [item.record for item in self.merged]

    def summary(self) -> dict:
        return {
            "merged": len(self.merged),
            "conflicts": len(self.conflicts),
            "deduped": self.deduped,
            "conflict_record_ids": sorted({item.record_id for item in self.conflicts}),
        }


# ---------------------------------------------------------------------------
# 两路合并（接口为准、文件补缺）
# ---------------------------------------------------------------------------


def _index_by_key(records: Iterable[ExecutionRecord]) -> dict[str, list[ExecutionRecord]]:
    index: dict[str, list[ExecutionRecord]] = {}
    for record in records:
        key = (record.record_id or "").strip()
        if not key:
            continue  # 无编号的记录没有合并键（解析节点已拒判，不会走到这里）
        index.setdefault(key, []).append(record)
    return index


def merge_sources(
    interface: Sequence[ExecutionRecord],
    file_records: Sequence[ExecutionRecord],
) -> MergeResult:
    """按 record_id 合并接口路与文件路：接口为准、文件补缺、冲突拒判。

    返回 :class:`MergeResult`；``merged`` 保序（接口侧顺序在前，文件独有能力在后），
    同输入重复调用结果一致（幂等）。
    """
    result = MergeResult()
    # 先各自处理同一路内部的重复编号（一致 → 去重；不一致 → 口径冲突拒判），
    # 再对两路的「干净记录」做跨路合并 —— 合并键在每一路内至多一条代表。
    clean_interface, intra_conflicts, dedup_i = flag_duplicate_record_ids(interface)
    clean_file, intra_conflicts_f, dedup_f = flag_duplicate_record_ids(file_records)
    result.conflicts.extend(intra_conflicts)
    result.conflicts.extend(intra_conflicts_f)
    result.deduped = dedup_i + dedup_f

    interface_index = _index_by_key(clean_interface)
    file_index = _index_by_key(clean_file)

    seen: set[str] = set()
    # 第一遍：接口侧顺序（含两侧都有的键）。
    for key in list(interface_index) + [k for k in file_index if k not in interface_index]:
        if key in seen:
            continue
        seen.add(key)
        interface_rows = interface_index.get(key, [])
        file_rows = file_index.get(key, [])

        if interface_rows and not file_rows:
            base = interface_rows[0]
            result.merged.append(
                MergedRecord(
                    record=base,
                    field_sources={name: SOURCE_INTERFACE for name in COMPARED_FIELDS},
                    origins=(SOURCE_INTERFACE,),
                )
            )
            continue
        if file_rows and not interface_rows:
            first = file_rows[0]
            result.merged.append(
                MergedRecord(
                    record=first,
                    field_sources={name: SOURCE_FILE for name in COMPARED_FIELDS},
                    origins=(SOURCE_FILE,),
                )
            )
            continue

        # 两侧都有：逐字段比较。
        base = interface_rows[0]
        other = file_rows[0]
        conflicts: list[FieldConflict] = []
        field_sources: dict[str, str] = {}
        filled: dict[str, Any] = {}
        for name in COMPARED_FIELDS:
            left_value = getattr(base, name)
            right_value = getattr(other, name)
            if _is_empty(left_value) and not _is_empty(right_value):
                # 接口缺、文件有 → 文件补缺，来源标记文件路。
                filled[name] = right_value
                field_sources[name] = SOURCE_FILE
            elif _values_equal(left_value, right_value):
                field_sources[name] = SOURCE_INTERFACE
            else:
                conflicts.append(
                    FieldConflict(
                        record_id=key,
                        field_name=name,
                        left_value=left_value,
                        right_value=right_value,
                    )
                )
        if conflicts:
            # 冲突拒判：不择一、不静默取一边。
            result.conflicts.append(
                RecordConflict(
                    record_id=key,
                    conflicts=tuple(conflicts),
                    detail="接口与文件对同一记录编号的字段取值不一致，交质控员核对哪一条是真的",
                    left_record=base,
                    right_record=other,
                )
            )
            continue
        merged_record = replace(base, **filled) if filled else base
        result.merged.append(
            MergedRecord(record=merged_record, field_sources=field_sources, origins=(SOURCE_INTERFACE, SOURCE_FILE))
        )
    result.conflicts.sort(key=lambda item: item.record_id)
    return result


def flag_duplicate_record_ids(
    records: Sequence[ExecutionRecord],
) -> tuple[list[ExecutionRecord], list[RecordConflict], int]:
    """单来源记录的重复编号检测（金标准输入 / 单文件投递走这条路）。

    返回 ``(干净记录, 冲突清单, 去重条数)``：

    * 同 record_id 且取值字段完全一致 → 保留首条（同一事件的重复投递，计次一次）；
    * 同 record_id 但取值不同 → 进冲突清单（E_SOURCE_CONFLICT），拒判不择一。
    """
    index = _index_by_key(records)
    clean: list[ExecutionRecord] = []
    conflicts: list[RecordConflict] = []
    deduped = 0
    seen: set[str] = set()
    for record in records:
        key = (record.record_id or "").strip()
        if not key:
            clean.append(record)
            continue
        if key in seen:
            continue
        seen.add(key)
        rows = index.get(key, [])
        if len(rows) <= 1:
            clean.append(record)
            continue
        first = rows[0]
        differing = [
            FieldConflict(
                record_id=key,
                field_name=name,
                left_value=getattr(first, name),
                right_value=getattr(other, name),
                left_source="首条",
                right_source="重复行",
            )
            for other in rows[1:]
            for name in COMPARED_FIELDS
            if not _values_equal(getattr(first, name), getattr(other, name))
        ]
        if differing:
            conflicts.append(
                RecordConflict(
                    record_id=key,
                    conflicts=tuple(differing),
                    detail="同一记录编号出现内容不一致的记录（接口与文件两侧说法不同），拒判交人工核对",
                    left_record=first,
                    right_record=rows[1],
                )
            )
        else:
            deduped += len(rows) - 1
            clean.append(first)
    conflicts.sort(key=lambda item: item.record_id)
    return clean, conflicts, deduped


# ---------------------------------------------------------------------------
# 跨科室代管检测
# ---------------------------------------------------------------------------


def detect_cross_ward_proxy(
    record: ExecutionRecord,
    slots: Sequence[DutySlot],
    synonym_table: Optional[SynonymTable] = None,
) -> Optional[str]:
    """跨科室代管检测：返回 ``E_CROSS_WARD_PROXY`` 或 ``None``。

    判定条件（两条都要满足）：

    1. 该病区当日排班里**没有**该工号（记录 staff_id 与该病区排班不匹配）；
    2. 有**正面证据**表明该工号登记在别处 —— 同义词表登记的其他病区，或本批
       排班中该工号出现在其他病区。

    只有条件 1 没有条件 2（排班缺口，工号查无此人）→ 不判代管，交给日频次算子
    按 ``E_ROSTER_MISSING`` 待人工（金标准 S1-013 / S1-016 同此纪律）。
    """
    staff_id = (record.staff_id or "").strip()
    if not staff_id:
        return None
    for slot in slots:
        if slot.ward_code == record.ward_code and slot.day == record.day and slot.staff_id == staff_id:
            return None  # 本病区当日有排班 → 不是代管
    if synonym_table is not None:
        entry = synonym_table.by_staff_id(staff_id)
        if entry is not None and entry.ward_code and entry.ward_code != record.ward_code:
            return E_CROSS_WARD_PROXY
    for slot in slots:
        if slot.staff_id == staff_id and slot.ward_code != record.ward_code:
            return E_CROSS_WARD_PROXY
    return None
