"""工作日历装载与口径缺失降级（任务 30 · M-C 判定内核）。

按 ``calendar_version`` 装载 :class:`core_system_check.calendars.work_calendar.WorkCalendar`
（**包装，不重复实现**日历逻辑），给判定内核三件事：

1. :meth:`EngineCalendar.is_workday` —— ``bool | None``，``None`` = 口径未登记；
2. :meth:`EngineCalendar.period_breakdown` —— 某期间内工作日 / 法定假日 / 调休上班日 /
   口径未登记日期的覆盖区间查询；
3. :meth:`EngineCalendar.row_marker` —— 判定行应携带的口径标记（``calendar_version`` +
   来源 ``live`` / ``snapshot`` + 中文标记）。快照来源标记为「口径来自离线快照」
   （:data:`~core_system_check.calendars.work_calendar.OFFLINE_SNAPSHOT_LABEL`），
   未覆盖年度为「口径未登记」，供导出时说明，**降级绝不静默**。

降级纪律（写死）：

* **版本缺失（未注入日历）或该日期不在日历覆盖范围（``is_workday`` 返回 ``None``）→
  标「口径未登记」而非按默认工作日处理** —— 频次算子把相关判定转待人工
  （reason_code ``E_CALENDAR_UNREGISTERED``，经 :mod:`core_system_check.engine.reasons`
  登记，不改 ``errors.py`` 基础表）。
* 排班槽位与日历冲突时**以排班槽位为准**（院内停诊 / 补班以排班表为登记口径，
  见 tests/gold S1-014 / S1-015 / S3-009 / S3-010 标注），冲突在 ``operator_params`` 留痕。
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Iterable, Optional, Sequence

from core_system_check.calendars import build_calendar
from core_system_check.calendars.work_calendar import (
    OFFLINE_SNAPSHOT_LABEL,
    SOURCE_LIVE,
    SOURCE_SNAPSHOT,
    UNREGISTERED_LABEL,
    WorkCalendar,
)
import core_system_check.engine.reasons  # noqa: F401  （导入即登记引擎自有原因码）

#: 口径未登记原因码（登记于 :mod:`core_system_check.engine.reasons`）。
E_CALENDAR_UNREGISTERED = "E_CALENDAR_UNREGISTERED"

_PERIOD_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def years_in_period(period: str) -> tuple[int, ...]:
    """从期间串（``YYYY-MM``）取年度；形态不符返回空元组（不猜）。"""
    match = _PERIOD_RE.match(str(period or "").strip())
    return (int(match.group(1)),) if match else ()


def calendar_years_for(
    period: str = "",
    records: Sequence[object] = (),
    slots: Sequence[object] = (),
    operations: Sequence[object] = (),
) -> tuple[int, ...]:
    """判定批次需要覆盖的日历年度：期间年度 ∪ 记录/排班/手术日期年度。

    跨年批次（如金标准 S7-005 的 2025-12-29 记录落在 2026-01 期间）两个年度都要覆盖，
    否则 2025 一侧会被误标「口径未登记」。
    """
    years = set(years_in_period(period))
    for item in records:
        day = getattr(item, "day", None)
        if isinstance(day, dt.date):
            years.add(day.year)
    for item in slots:
        day = getattr(item, "day", None)
        if isinstance(day, dt.date):
            years.add(day.year)
    for item in operations:
        for attr in ("started_at", "ended_at"):
            value = getattr(item, attr, None)
            if isinstance(value, dt.datetime):
                years.add(value.date().year)
    return tuple(sorted(years))


class EngineCalendar:
    """WorkCalendar 的判定内核包装（口径缺失时全部返回「未登记」，不抛默认值）。"""

    def __init__(self, calendar: Optional[WorkCalendar] = None) -> None:
        self._calendar = calendar

    # -- 装载 ------------------------------------------------------------------

    @classmethod
    def load(
        cls,
        years: Iterable[int] | int,
        *,
        offline: bool = True,
        snapshot_dir: Optional[str] = None,
    ) -> "EngineCalendar":
        """按年度装载工作日历（缺省离线快照口径，测试与批处理可复现）。

        ``offline=False`` 时先抓取公开来源、失败自动降级快照（抓取层职责）。
        年度集合为空 → 返回未装载的 EngineCalendar（相关判定标「口径未登记」）。
        """
        year_tuple = (years,) if isinstance(years, int) else tuple(years)
        year_tuple = tuple(sorted({int(y) for y in year_tuple}))
        if not year_tuple:
            return cls(None)
        return cls(build_calendar(year_tuple, offline=offline, snapshot_dir=snapshot_dir))

    @property
    def registered(self) -> bool:
        """是否装载了日历（False = 版本缺失，相关判定标「口径未登记」）。"""
        return self._calendar is not None

    @property
    def inner(self) -> Optional[WorkCalendar]:
        return self._calendar

    # -- 查询 ------------------------------------------------------------------

    def is_workday(self, day: dt.date) -> Optional[bool]:
        """``True`` 工作日 / ``False`` 非工作日 / ``None`` 口径未登记（版本缺失或年度未覆盖）。"""
        if self._calendar is None:
            return None
        return self._calendar.is_workday(day)

    def is_holiday(self, day: dt.date) -> Optional[bool]:
        """是否法定节假日放假日；``None`` = 口径未登记。"""
        if self._calendar is None:
            return None
        return self._calendar.is_holiday(day)

    def is_adjusted_workday(self, day: dt.date) -> Optional[bool]:
        """是否调休上班日；``None`` 同上 = 口径未登记。"""
        if self._calendar is None:
            return None
        return self._calendar.is_adjusted_workday(day)

    def source_for(self, day: dt.date) -> Optional[str]:
        """来源标记：``live`` / ``snapshot`` / ``None``（未覆盖）。"""
        if self._calendar is None:
            return None
        return self._calendar.source_for(day.year)

    def version_for(self, day: dt.date) -> Optional[str]:
        """该年度的 ``calendar_version``（如 ``cal-2026-f18e1cff``）；未覆盖返回 None。"""
        if self._calendar is None:
            return None
        return self._calendar.version_for(day.year)

    def label_for(self, day: dt.date) -> str:
        """批次应携带的中文标记：「口径来自离线快照」/「口径未登记」/ 空串（live）。"""
        if self._calendar is None:
            return UNREGISTERED_LABEL
        return self._calendar.label_for(day.year)

    def row_marker(self, day: dt.date) -> dict:
        """判定行应携带的日历口径标记（随 ``operator_params`` 落库 / 导出）。"""
        if self._calendar is None:
            return {
                "registered": False,
                "calendar_version": "",
                "source": "",
                "label": UNREGISTERED_LABEL,
                "reason_code": E_CALENDAR_UNREGISTERED,
            }
        version = self._calendar.version_for(day.year)
        source = self._calendar.source_for(day.year)
        label = self._calendar.label_for(day.year)
        return {
            "registered": source is not None,
            "calendar_version": version or "",
            "source": source or "",
            "label": label,
            "reason_code": "" if source is not None else E_CALENDAR_UNREGISTERED,
        }

    # -- 覆盖区间查询 --------------------------------------------------------------

    def period_breakdown(self, start: dt.date, end: dt.date) -> dict:
        """区间内的工作日 / 假日 / 调休上班日 / 口径未登记日期清单。

        未装载日历（版本缺失）时：区间内全部日期进 ``uncovered`` —— 相关判定一律
        「口径未登记」，不按默认工作日处理。
        """
        if end < start:
            raise ValueError(f"区间终点 {end} 早于起点 {start}")
        if self._calendar is None:
            uncovered = [
                start + dt.timedelta(days=i) for i in range((end - start).days + 1)
            ]
            return {
                "workdays": [],
                "holidays": [],
                "adjusted_workdays": [],
                "uncovered": uncovered,
                "registered": False,
            }
        return {
            "workdays": self._calendar.workdays_in(start, end),
            "holidays": self._calendar.holidays_in(start, end),
            "adjusted_workdays": self._calendar.adjusted_workdays_in(start, end),
            "uncovered": self._calendar.uncovered_dates_in(start, end),
            "registered": True,
        }

    # -- 登记 ------------------------------------------------------------------

    def registration(self) -> dict:
        """可复现登记信息（随批次落库）：版本 + 来源 + 抓取失败记录。"""
        if self._calendar is None:
            return {
                "registered": False,
                "covered_years": [],
                "years": {},
                "fetch_failures": [],
                "label": UNREGISTERED_LABEL,
            }
        payload = self._calendar.registration()
        payload["registered"] = True
        return payload

    def covered_years(self) -> tuple[int, ...]:
        return self._calendar.covered_years if self._calendar else ()


__all__ = [
    "EngineCalendar",
    "calendar_years_for",
    "years_in_period",
    "OFFLINE_SNAPSHOT_LABEL",
    "SOURCE_LIVE",
    "SOURCE_SNAPSHOT",
    "UNREGISTERED_LABEL",
]