"""离线快照读取：仓库内置脱敏年度日历快照（断网兜底）。

快照文件位于 ``calendars/snapshot/snapshot_<年度>.yaml``，头部标注**来源文号、
发布机关、生效年度、检索日期**与原文地址——快照是官方通知原文的脱敏整理，
不是院内数据，也不含任何患者信息。

快照只落**能核对到官方原文的年份**（当前：2025、2026）。未覆盖年度的查询
抛 :data:`~core_system_check.calendars.errors.E_CAL_YEAR_UNCOVERED`，由上层
返回「口径未登记」，绝不猜。
"""

from __future__ import annotations

import datetime as dt
import pathlib
from typing import Optional

import yaml

from .errors import E_CAL_YEAR_UNCOVERED, CalendarFetchError
from .model import CalendarData

SNAPSHOT_DIR = pathlib.Path(__file__).resolve().parent / "snapshot"
_GLOB = "snapshot_*.yaml"


def covered_snapshot_years(snapshot_dir: Optional[pathlib.Path | str] = None) -> tuple[int, ...]:
    """仓库内置快照覆盖的年度（升序）。"""
    base = pathlib.Path(snapshot_dir) if snapshot_dir else SNAPSHOT_DIR
    years: list[int] = []
    for path in sorted(base.glob(_GLOB)):
        tail = path.stem.rsplit("_", 1)[-1]
        if tail.isdigit():
            years.append(int(tail))
    return tuple(sorted(years))


def load_snapshot(year: int, snapshot_dir: Optional[pathlib.Path | str] = None) -> CalendarData:
    """读取指定年度的离线快照（来源标记 ``snapshot=True``）。

    :raises CalendarFetchError: ``E_CAL_YEAR_UNCOVERED``（快照未覆盖该年度）。
    :raises ValueError: 快照文件结构损坏（内部不变量，正常不落盘此形态）。
    """
    base = pathlib.Path(snapshot_dir) if snapshot_dir else SNAPSHOT_DIR
    path = base / f"snapshot_{year}.yaml"
    if not path.exists():
        raise CalendarFetchError(
            E_CAL_YEAR_UNCOVERED,
            f"仓库内置快照未覆盖 {year} 年（{path.name} 不存在），口径不猜",
        )
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path} 不是合法的快照 YAML（顶层应为映射）")
    for key in ("year", "source_doc", "source_org", "holidays", "workdays_adjusted"):
        if key not in raw:
            raise ValueError(f"{path} 缺少快照必填字段：{key}")
    if int(raw["year"]) != year:
        raise ValueError(f"{path} 的生效年度（{raw['year']}）与请求年度（{year}）不一致")
    published = raw.get("published_on")
    retrieved = raw.get("retrieved_at")
    return CalendarData(
        year=year,
        holidays=tuple(raw["holidays"]),
        workdays_adjusted=tuple(raw["workdays_adjusted"]),
        source_doc=str(raw["source_doc"]),
        source_org=str(raw["source_org"]),
        source_url=str(raw.get("source_url", "")),
        published_on=dt.date.fromisoformat(str(published)) if published else None,
        retrieved_at=dt.date.fromisoformat(str(retrieved)) if retrieved else None,
        snapshot=True,
    )