"""任务 24：实体绑定——姓名 / 职称 / 工号三种写法归一到 staff_id。

院内材料里同一个医师有三种常见写法：纯姓名（「张伟」）、姓名+职称
（「张伟 主任医师」或姓名字段带职称后缀）、纯工号（「10023」）。判定内核
只认 ``staff_id``，绑定层负责归一；**归不了的一律拒判，绝不择一**：

* 一个姓名对应多个工号 → ``E_ENTITY_CONFLICT``（实体冲突，计入待人工）；
* 同义词表无映射 → ``E_ENTITY_UNBOUND``（实体未绑定，计入待人工）；
* 记录同时带姓名与工号、但两者指向不同人 → 同样 ``E_ENTITY_CONFLICT``。

批量下的部分失败隔离：单条绑定失败只进 ``unresolved`` 清单，同批其他记录
照常交付判定，不因一条失败丢掉整批。

错误码经 :func:`~core_system_check.errors.register_error_codes` 登记（幂等）。
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence, Union

import yaml

from core_system_check.adapters.base import ExecutionRecord
from core_system_check.errors import ErrorCode, all_codes, register_error_codes

BINDING_ERROR_CODES: tuple[ErrorCode, ...] = (
    ErrorCode(
        code="E_ENTITY_CONFLICT",
        meaning="实体冲突：同一姓名对应多个工号（或姓名与工号指向不同人），无法唯一确定",
        action="人工登记同义词表消歧；不择一，计入待人工",
    ),
    ErrorCode(
        code="E_ENTITY_UNBOUND",
        meaning="实体未绑定：姓名 / 职称 / 工号在同义词表中无映射",
        action="在科室同义词表补登记映射（带来源与生效日期），计入待人工",
    ),
)

try:
    register_error_codes(BINDING_ERROR_CODES)
except KeyError:
    # 幂等：基础表或其他模块已登记同码时不重复登记（重复码本身会被拒绝）
    missing = [c.code for c in BINDING_ERROR_CODES if c.code not in all_codes()]
    if missing:
        raise

DEFAULT_SYNONYM_PATH = pathlib.Path(__file__).with_name("staff_synonyms.yaml")

#: 匹配途径（绑定证据，导出时可回指「凭哪条映射归一」）
VIA_STAFF_ID = "staff_id"
VIA_NAME = "name"
VIA_NAME_TITLE = "name+title"


@dataclass(frozen=True)
class SynonymEntry:
    """一条人工登记的映射。"""

    staff_name: str
    staff_id: str
    staff_title: str = ""
    ward_code: str = ""
    source: str = ""
    effective_from: str = ""

    def __post_init__(self) -> None:
        if not self.staff_name.strip():
            raise ValueError("staff_name 必填非空")
        if not self.staff_id.strip():
            raise ValueError("staff_id 必填非空")


class SynonymTable:
    """同义词表：按姓名 / 姓名+职称 / 工号三种键建索引。"""

    def __init__(self, entries: Iterable[SynonymEntry | dict]) -> None:
        self.entries: tuple[SynonymEntry, ...] = tuple(
            item if isinstance(item, SynonymEntry) else SynonymEntry(**item) for item in entries
        )
        self._by_name: dict[str, list[SynonymEntry]] = {}
        self._by_name_title: dict[tuple[str, str], list[SynonymEntry]] = {}
        self._by_id: dict[str, SynonymEntry] = {}
        for entry in self.entries:
            self._by_name.setdefault(entry.staff_name.strip(), []).append(entry)
            if entry.staff_title:
                key = (entry.staff_name.strip(), entry.staff_title.strip())
                self._by_name_title.setdefault(key, []).append(entry)
            existing = self._by_id.get(entry.staff_id)
            if existing is not None and existing.staff_name != entry.staff_name:
                # 同一工号登记了两个姓名 → 登记质量问题，拒判交人工
                self._by_id[entry.staff_id + "#ambiguous"] = entry
            else:
                self._by_id[entry.staff_id] = entry

    @classmethod
    def from_yaml(cls, path: Optional[str | pathlib.Path] = None) -> "SynonymTable":
        """从同义词表 YAML 装载（缺文件报 E_FILE_NOT_FOUND，由调用方处置）。"""
        file_path = pathlib.Path(path) if path else DEFAULT_SYNONYM_PATH
        raw = yaml.safe_load(file_path.read_text(encoding="utf-8")) or {}
        entries = raw.get("entries") or []
        if not isinstance(entries, list):
            raise ValueError(f"{file_path} 的 entries 必须是列表")
        return cls(entries)

    # -- 查询 -------------------------------------------------------------------

    def by_staff_id(self, staff_id: str) -> Optional[SynonymEntry]:
        key = staff_id.strip()
        if key + "#ambiguous" in self._by_id:
            return None  # 工号歧义 → 拒判
        return self._by_id.get(key)

    def by_name(self, staff_name: str) -> list[SynonymEntry]:
        return list(self._by_name.get(staff_name.strip(), []))

    def by_name_title(self, staff_name: str, staff_title: str) -> list[SynonymEntry]:
        return list(self._by_name_title.get((staff_name.strip(), staff_title.strip()), []))


@dataclass
class BoundRecord:
    """绑定成功：原记录 + 归一出的 staff_id + 匹配途径。"""

    record: ExecutionRecord
    staff_id: str
    matched_via: str
    entry_source: str = ""


@dataclass
class UnboundRecord:
    """绑定失败（进待人工，不丢弃原文）。"""

    record: ExecutionRecord
    reason_code: str
    detail: str


@dataclass
class BindResult:
    """批量绑定产物：bound 与 unresolved 分离，互不牵连。"""

    bound: list[BoundRecord] = field(default_factory=list)
    unresolved: list[UnboundRecord] = field(default_factory=list)

    @property
    def pending_manual(self) -> int:
        """计入待人工的条数（冲突 + 未绑定）。"""
        return len(self.unresolved)

    def summary(self) -> dict:
        return {
            "total": len(self.bound) + len(self.unresolved),
            "bound": len(self.bound),
            "unresolved": len(self.unresolved),
            "pending_manual": self.pending_manual,
            "conflicts": sum(1 for u in self.unresolved if u.reason_code == "E_ENTITY_CONFLICT"),
            "unbound": sum(1 for u in self.unresolved if u.reason_code == "E_ENTITY_UNBOUND"),
        }


def _split_combined_name(raw_name: str, raw_title: str) -> tuple[str, str]:
    """拆「姓名 职称」合并写法：姓名字段里混入职称后缀时归位。

    例：staff_name=「张伟 主任医师」且 staff_title 为空 →（「张伟」,「主任医师」）。
    职称线索 = 尾段以「医师 / 技师 / 护士 / 长」结尾；不满足则原样当姓名。
    """
    name = raw_name.strip()
    title = raw_title.strip()
    if title or not name:
        return name, title
    parts = name.split()
    if len(parts) >= 2:
        head, tail = parts[0], parts[-1]
        if tail.endswith(("医师", "技师", "护士", "医师长")) or tail in {"主任", "副主任"}:
            return head, tail
    return name, title


def bind_one(record: ExecutionRecord, table: SynonymTable) -> Union[BoundRecord, UnboundRecord]:
    """单条记录的绑定判定（冲突拒判，绝不择一）。"""
    name, title = _split_combined_name(record.staff_name, record.staff_title)
    staff_id = (record.staff_id or "").strip()

    # 写法一：纯工号（或工号优先）
    if staff_id:
        entry = table.by_staff_id(staff_id)
        if entry is None and name:
            # 工号查无此键但姓名能查到别的工号 → 身份错位，拒判
            by_name = table.by_name(name)
            if by_name and any(e.staff_id != staff_id for e in by_name):
                return UnboundRecord(
                    record,
                    "E_ENTITY_CONFLICT",
                    f"记录工号「{staff_id}」与姓名「{name}」对应的工号不一致，拒判不择一",
                )
            return UnboundRecord(
                record, "E_ENTITY_UNBOUND", f"工号「{staff_id}」在同义词表中无映射"
            )
        if entry is not None:
            if name and entry.staff_name != name and not entry.staff_name.startswith(name):
                return UnboundRecord(
                    record,
                    "E_ENTITY_CONFLICT",
                    f"工号「{staff_id}」登记姓名「{entry.staff_name}」与记录姓名「{name}」不一致",
                )
            return BoundRecord(record, entry.staff_id, VIA_STAFF_ID, entry.source)

    # 写法二：姓名（可带职称收窄）
    if not name:
        return UnboundRecord(record, "E_ENTITY_UNBOUND", "记录无姓名且无工号，无法绑定")

    candidates = table.by_name(name)
    if not candidates:
        # 合并写法兜底：整串「姓名 职称」直接当姓名查一次
        candidates = table.by_name(record.staff_name.strip())
    if not candidates:
        return UnboundRecord(record, "E_ENTITY_UNBOUND", f"姓名「{name}」在同义词表中无映射")

    distinct_ids = {e.staff_id for e in candidates}
    if len(distinct_ids) == 1:
        entry = candidates[0]
        via = VIA_NAME_TITLE if (title and entry.staff_title == title) else VIA_NAME
        return BoundRecord(record, entry.staff_id, via, entry.source)

    # 一名多工号：职称能唯一收窄才判，否则拒判
    if title:
        narrowed = table.by_name_title(name, title)
        narrowed_ids = {e.staff_id for e in narrowed}
        if len(narrowed_ids) == 1:
            entry = narrowed[0]
            return BoundRecord(record, entry.staff_id, VIA_NAME_TITLE, entry.source)

    listed = "、".join(sorted(distinct_ids))
    return UnboundRecord(
        record,
        "E_ENTITY_CONFLICT",
        f"姓名「{name}」对应多个工号（{listed}），实体冲突拒判，不择一",
    )


def bind_records(
    records: Sequence[ExecutionRecord],
    table: Union[SynonymTable, Iterable[SynonymEntry | dict]],
) -> BindResult:
    """批量绑定：失败记录进 ``unresolved``，其余照常交付（部分失败隔离）。"""
    if not isinstance(table, SynonymTable):
        table = SynonymTable(table)
    result = BindResult()
    for record in records:
        outcome = bind_one(record, table)
        if isinstance(outcome, BoundRecord):
            result.bound.append(outcome)
        else:
            result.unresolved.append(outcome)
    return result