"""失败时保留上次结果：内存 + 可选 JSON 缓存文件。

spec §7 失败路径表的硬要求：取数失败**不覆盖上一批结论**。适配器把每次成功
取数写进 :class:`ResultCache`；下次失败时从缓存取回旧数据，返回结构带
``carried_over=True``（「沿用上次结果」标记），重试入口就是再次调用 fetch。

缓存文件只存内部结构需要的最小字段（时间序列化为 ISO 8601），不存任何凭据。
"""

from __future__ import annotations

import json
import pathlib
from dataclasses import asdict
from datetime import datetime
from typing import Optional

from core_system_check.adapters.base import DutySlot, ExecutionRecord, OperationEvent

_CACHE_KINDS = {
    "records": ExecutionRecord,
    "duty_slots": DutySlot,
    "operations": OperationEvent,
}


def _serialize(item: object) -> dict:
    data = asdict(item)
    for key, value in list(data.items()):
        if isinstance(value, datetime):
            data[key] = value.isoformat(sep=" ")
    return data


def _deserialize(kind: str, raw: dict):
    cls = _CACHE_KINDS[kind]
    data = dict(raw)
    if cls is ExecutionRecord:
        data["occurred_at"] = datetime.fromisoformat(data["occurred_at"])
    elif cls is OperationEvent:
        data["started_at"] = datetime.fromisoformat(data["started_at"])
        data["ended_at"] = datetime.fromisoformat(data["ended_at"])
    elif cls is DutySlot:
        data["day"] = datetime.fromisoformat(data["day"]).date()
    return cls(**data)


class ResultCache:
    """按（ward_code, period）维度保留上次成功取数。

    ``cache_path`` 可注入：给定后成功结果同步落盘（进程重启仍能沿用）；
    不给定则仅内存保留。读写失败不抛（缓存是兜底，不是主路径）。
    """

    def __init__(self, cache_path: Optional[str | pathlib.Path] = None) -> None:
        self._memory: dict[tuple[str, str, str], list] = {}
        self._path = pathlib.Path(cache_path) if cache_path else None

    # -- 写入 -----------------------------------------------------------------
    def save(self, kind: str, ward_code: str, period: str, items: list) -> None:
        key = (kind, ward_code, period)
        self._memory[key] = list(items)
        if self._path is None:
            return
        try:
            store = self._load_file()
            store[key[0]] = store.get(key[0], {})
            store[key[0]][f"{ward_code}|{period}"] = [_serialize(i) for i in items]
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(
                json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except (OSError, ValueError, TypeError):
            # 缓存落盘失败不影响主流程（内存里仍有）
            pass

    # -- 读取 -----------------------------------------------------------------
    def load(self, kind: str, ward_code: str, period: str) -> Optional[list]:
        key = (kind, ward_code, period)
        if key in self._memory:
            return list(self._memory[key])
        if self._path is None:
            return None
        store = self._load_file()
        bucket = store.get(kind, {}).get(f"{ward_code}|{period}")
        if bucket is None:
            return None
        try:
            return [_deserialize(kind, raw) for raw in bucket]
        except (KeyError, TypeError, ValueError):
            return None

    def clear(self, kind: str, ward_code: str, period: str) -> None:
        self._memory.pop((kind, ward_code, period), None)
        if self._path is None:
            return
        try:
            store = self._load_file()
            store.get(kind, {}).pop(f"{ward_code}|{period}", None)
            self._path.write_text(
                json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except (OSError, ValueError):
            pass

    # -- 内部 -----------------------------------------------------------------
    def _load_file(self) -> dict:
        if self._path is None or not self._path.exists():
            return {}
        try:
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            return {}