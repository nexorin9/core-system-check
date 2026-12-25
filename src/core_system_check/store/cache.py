# -*- coding: utf-8 -*-
"""增量缓存：键 ``sha256(病区|期间|记录内容|规则集版本)``，命中即跳过（任务 49）。

口径（与 spec.md §5「容量与存储演进」一致）：

* **记录内容按 ``record_id`` 排序后规范化拼接再哈希**——同一批记录无论
  以什么顺序进来，键都一样（可复现）；
* ``rule_set_version`` 参与哈希——口径版本一变，键自然失效，旧键不会再
  被命中（不需要显式清缓存）；
* 命中即跳过：:func:`should_skip` 为真时，跑批流水线跳过「判定 → 落库」
  整段（取数阶段必须先发生——键依赖记录内容，所以缓存检查在取数之后、
  判定之前；这也正是「跳过的是重算」的准确含义）。

分隔符用不可打印字符 ``\\x1f``（字段间）/ ``\\x1e``（记录间），不用字面
``|``：记录正文是自由文本，可能含 ``|``，字面拼接会产生键碰撞注入
（两条不同记录拼出同一段哈希材料）。规范里的 ``|`` 是概念分隔，实现用
安全分隔符；``batch_ref``（病区/期间/规则集都是受控 token）仍用字面
``|``，与写回幂等键同形。
"""

from __future__ import annotations

import hashlib
from typing import Iterable, Optional

from core_system_check.adapters.base import ExecutionRecord
from core_system_check.store.repo import CacheEntry, CacheRepository

_FIELD_SEP = "\x1f"
_RECORD_SEP = "\x1e"


def _record_blob(record: ExecutionRecord) -> str:
    """一条记录的规范化字段拼接。

    纳入哈希的字段 = 会影响判定结论或证据行回指的全部字段：
    ``record_id / ward_code / record_type / occurred_at / minute_precision /
    needs_semantic / semantic_hint / staff_id / staff_name / staff_title /
    text / source_line``。

    **不纳入**：``inpatient_no``（脱敏定位键，不参与任何判定）、
    ``source_file``（导出路径不是内容——同一份导出换个落盘路径不应使
    缓存失效；证据回指用 source_line + record_id 已足够定位）。
    """
    return _FIELD_SEP.join(
        [
            record.record_id,
            record.ward_code,
            record.record_type,
            record.occurred_at.isoformat(),
            "1" if record.minute_precision else "0",
            "1" if record.needs_semantic else "0",
            record.semantic_hint,
            record.staff_id,
            record.staff_name,
            record.staff_title,
            record.text,
            str(record.source_line),
        ]
    )


def normalize_records(records: Iterable[ExecutionRecord]) -> str:
    """记录集 → 规范化文本：按 ``record_id`` 排序后逐条拼接（可复现）。

    ``record_id`` 重复时稳定排序保留输入相对序——同一路解析产物两次
    规范化结果一致；跨源合并后的重复键冲突属任务 24 的拒判范围，
    不在缓存层兜底。
    """
    ordered = sorted(records, key=lambda item: item.record_id)
    return _RECORD_SEP.join(_record_blob(record) for record in ordered)


def content_digest(records: Iterable[ExecutionRecord]) -> str:
    """记录内容摘要（不含病区/期间/规则集——同一段内容可被多键复用）。"""
    return hashlib.sha256(normalize_records(records).encode("utf-8")).hexdigest()


def cache_key(ward_code: str, period: str, digest: str, rule_set_version: str) -> str:
    """缓存键 = sha256(病区|期间|内容摘要|规则集版本)。"""
    material = _FIELD_SEP.join([ward_code, period, digest, rule_set_version])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def compute_cache_key(
    ward_code: str, period: str, records: Iterable[ExecutionRecord], rule_set_version: str
) -> str:
    """一步算键：规范化 → 内容摘要 → 缓存键。"""
    record_list = list(records)
    return cache_key(ward_code, period, content_digest(record_list), rule_set_version)


# ---------------------------------------------------------------------------
# should_skip / mark_cached / lookup 语义（任务 49 步骤 2 点名的三个入口）
# ---------------------------------------------------------------------------


def lookup(repo: CacheRepository, key: str) -> Optional[CacheEntry]:
    """按键查登记；未命中返回 None。"""
    return repo.lookup(key)


def should_skip(
    repo: CacheRepository,
    ward_code: str,
    period: str,
    records: Iterable[ExecutionRecord],
    rule_set_version: str,
) -> bool:
    """命中即跳过：该 (病区, 期间, 内容, 规则集) 已经算过并落库了吗？

    为真时调用方**跳过判定与落库整段**，直接沿用库里该批次的结论
    （``VerdictRepository.list_for_batch``）。规则集版本变了键就变，
    旧登记自然失效——这就是「键随口径版本变化自然失效」的实现位置。
    """
    key = compute_cache_key(ward_code, period, records, rule_set_version)
    return repo.lookup(key) is not None


def mark_cached(
    repo: CacheRepository,
    batch_ref: str,
    ward_code: str,
    period: str,
    records: Iterable[ExecutionRecord],
    rule_set_version: str,
) -> str:
    """判定落库完成后登记缓存键，返回键值。同键重复登记幂等（刷新指向）。"""
    record_list = list(records)
    digest = content_digest(record_list)
    key = cache_key(ward_code, period, digest, rule_set_version)
    repo.mark_cached(key, batch_ref, digest)
    return key
