"""WorkCalendar：工作日口径查询入口（live 抓取 → 失败降级快照，带标记）。

来源标记（任务 17 第 5 步）：``source_for(year)`` 返回 ``live`` / ``snapshot``；
``label_for(year)`` 返回批次应携带的中文标记——快照来源为「口径来自离线快照」，
未覆盖年份为「口径未登记」。**降级绝不静默**：标记随数据返回，供判定行 /
批次摘要消费，不静默用过期日历判达标。
"""

from __future__ import annotations

import datetime as dt
from typing import Iterable, Iterator, Mapping, Optional

from .model import CalendarData

SOURCE_LIVE = "live"
SOURCE_SNAPSHOT = "snapshot"

#: 批次标记文案：口径来自仓库内置离线快照（断网兜底）时使用。
OFFLINE_SNAPSHOT_LABEL = "口径来自离线快照"
#: 批次标记文案：该年度无已登记口径（快照与抓取都未覆盖），相关判定标「口径未登记」。
UNREGISTERED_LABEL = "口径未登记"


class WorkCalendar:
    """工作日口径查询入口。

    * :meth:`is_workday` 返回 ``bool | None``——``None`` = 口径未登记（该年度未覆盖）；
    * 区间查询：:meth:`workdays_in` / :meth:`holidays_in` /
      :meth:`adjusted_workdays_in` / :meth:`uncovered_dates_in`；
    * 来源标记：:meth:`source_for` 返回 ``live`` / ``snapshot`` / ``None``；
    * 版本：:meth:`version_for` 返回如 ``cal-2026-a1b2c3d4``；同内容重载版本不变，
      内容变化即升版本；:meth:`registration` 输出可落库的复现登记信息。
    """

    def __init__(
        self,
        entries: Mapping[int, CalendarData],
        fetch_failures: Iterable[tuple[int, str, str]] = (),
    ) -> None:
        self._entries: dict[int, CalendarData] = dict(entries)
        #: 抓取 / 快照失败记录 ``(年度, 错误码, 详情)``——降级不静默，批次摘要必须可见。
        self.fetch_failures: tuple[tuple[int, str, str], ...] = tuple(fetch_failures)

    # ------------------------------------------------------------------ 覆盖

    @property
    def covered_years(self) -> tuple[int, ...]:
        return tuple(sorted(self._entries))

    def entry(self, year: int) -> Optional[CalendarData]:
        return self._entries.get(year)

    def source_for(self, year: int) -> Optional[str]:
        """该年度口径的来源标记：``live`` / ``snapshot`` / ``None``（未覆盖）。"""
        data = self._entries.get(year)
        if data is None:
            return None
        return SOURCE_SNAPSHOT if data.snapshot else SOURCE_LIVE

    def label_for(self, year: int) -> str:
        """批次应携带的中文标记：「口径来自离线快照」/「口径未登记」/ 空串（live）。"""
        source = self.source_for(year)
        if source == SOURCE_SNAPSHOT:
            return OFFLINE_SNAPSHOT_LABEL
        if source == SOURCE_LIVE:
            return ""
        return UNREGISTERED_LABEL

    def version_for(self, year: int) -> Optional[str]:
        data = self._entries.get(year)
        return data.version if data is not None else None

    # ------------------------------------------------------------------ 查询

    def is_workday(self, day: dt.date) -> Optional[bool]:
        """``True`` 工作日 / ``False`` 非工作日 / ``None`` 口径未登记。"""
        data = self._entries.get(day.year)
        return None if data is None else data.is_workday(day)

    def is_holiday(self, day: dt.date) -> Optional[bool]:
        data = self._entries.get(day.year)
        return None if data is None else data.is_holiday(day)

    def is_adjusted_workday(self, day: dt.date) -> Optional[bool]:
        """是否调休上班日（周末补班；``is_workday`` 必为 True，不得误判）。"""
        data = self._entries.get(day.year)
        return None if data is None else data.is_adjusted_workday(day)

    def _dates(self, start: dt.date, end: dt.date) -> Iterator[dt.date]:
        if end < start:
            raise ValueError(f"区间终点 {end} 早于起点 {start}")
        cursor = start
        while cursor <= end:
            yield cursor
            cursor += dt.timedelta(days=1)

    def workdays_in(self, start: dt.date, end: dt.date) -> list[dt.date]:
        """区间内工作日列表（含调休上班日；未覆盖年度的日期不计入）。"""
        return [d for d in self._dates(start, end) if self.is_workday(d) is True]

    def holidays_in(self, start: dt.date, end: dt.date) -> list[dt.date]:
        """区间内法定节假日放假日列表。"""
        return [d for d in self._dates(start, end) if self.is_holiday(d) is True]

    def adjusted_workdays_in(self, start: dt.date, end: dt.date) -> list[dt.date]:
        """区间内调休上班日列表。"""
        return [d for d in self._dates(start, end) if self.is_adjusted_workday(d) is True]

    def uncovered_dates_in(self, start: dt.date, end: dt.date) -> list[dt.date]:
        """区间内口径未登记（年度未覆盖）的日期列表——判定侧应标「口径未登记」。"""
        return [d for d in self._dates(start, end) if d.year not in self._entries]

    # ------------------------------------------------------------------ 登记

    def registration(self) -> dict:
        """可复现登记信息（JSON 可序列化）：版本 + 来源 + 失败记录，随批次落库。"""
        return {
            "covered_years": list(self.covered_years),
            "years": {str(y): e.registration() for y, e in sorted(self._entries.items())},
            "fetch_failures": [
                {"year": y, "code": code, "detail": detail} for y, code, detail in self.fetch_failures
            ],
        }