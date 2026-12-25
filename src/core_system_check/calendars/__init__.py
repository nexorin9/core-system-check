"""公开工作日历：抓取（live）+ 断网兜底快照（snapshot）+ calendar_version 登记。

口径来源（spec.md §7 第六形态）：工作日历来自**国务院办公厅每年发布的节假日
安排通知**（含调休上班日），由 :mod:`.fetch` 抓取并登记 ``calendar_version``；
断网降级为仓库内置脱敏年度快照（:mod:`.snapshot`，标注来源文号与生效年度），
此时批次标「口径来自离线快照」（:data:`.work_calendar.OFFLINE_SNAPSHOT_LABEL`），
**不静默用过期日历判达标**。

给 M-C 判定内核 / 批次摘要（任务 19/30）的消费方式::

    from core_system_check.calendars import build_calendar, OFFLINE_SNAPSHOT_LABEL

    calendar = build_calendar([2026], offline=True)      # 断网 / 显式离线
    # 或 calendar = build_calendar([2026])               # 先抓取，失败自动降级快照
    verdict_flag = calendar.is_workday(dt.date(2026, 2, 16))   # bool | None（None=口径未登记）
    batch_label = calendar.label_for(2026)                    # 「口径来自离线快照」/「口径未登记」/ ""
    reg = calendar.registration()                             # 落库：cal-2026-a1b2c3d4 + 来源文号 + 失败记录
"""

from __future__ import annotations

from typing import Iterable, Optional, Union

from .errors import (
    CAL_ERROR_CODES,
    E_CAL_NET_UNREACHABLE,
    E_CAL_PAGE_CHANGED,
    E_CAL_TIMEOUT,
    E_CAL_YEAR_UNCOVERED,
    CalendarFetchError,
)
from .fetch import SOURCE_REGISTRY, HttpTransport, fetch_holiday_calendar, parse_notice
from .model import CalendarData
from .snapshot import SNAPSHOT_DIR, covered_snapshot_years, load_snapshot
from .work_calendar import (
    OFFLINE_SNAPSHOT_LABEL,
    SOURCE_LIVE,
    SOURCE_SNAPSHOT,
    UNREGISTERED_LABEL,
    WorkCalendar,
)


def build_calendar(
    years: Union[int, Iterable[int]],
    *,
    offline: bool = False,
    transport: Optional[object] = None,
    snapshot_dir: Optional[str] = None,
) -> WorkCalendar:
    """组装工作日历：优先公开来源抓取；抓取失败或显式 ``offline`` 时降级内置快照。

    * 降级**不静默**：快照来源的年度 ``source_for(year) == "snapshot"``，
      ``label_for(year) == "口径来自离线快照"``，失败原因记录在 ``fetch_failures``；
    * 抓取与快照都未覆盖的年度：``is_workday`` 返回 ``None``（「口径未登记」），不猜；
    * ``transport`` 注入传输层替身（仅测试数据层用；测试不得真联网）。
    """
    year_iter = (years,) if isinstance(years, int) else years
    entries: dict[int, CalendarData] = {}
    failures: list[tuple[int, str, str]] = []
    for year in sorted(set(year_iter)):
        data: Optional[CalendarData] = None
        if not offline:
            try:
                data = fetch_holiday_calendar(year, transport=transport)
            except CalendarFetchError as exc:
                failures.append((year, exc.code, exc.detail))
        if data is None:
            try:
                data = load_snapshot(year, snapshot_dir=snapshot_dir)
            except CalendarFetchError as exc:
                failures.append((year, exc.code, exc.detail))
        if data is not None:
            entries[year] = data
    return WorkCalendar(entries, failures)


__all__ = [
    "CAL_ERROR_CODES",
    "CalendarData",
    "CalendarFetchError",
    "E_CAL_NET_UNREACHABLE",
    "E_CAL_PAGE_CHANGED",
    "E_CAL_TIMEOUT",
    "E_CAL_YEAR_UNCOVERED",
    "OFFLINE_SNAPSHOT_LABEL",
    "SOURCE_LIVE",
    "SOURCE_REGISTRY",
    "SOURCE_SNAPSHOT",
    "SNAPSHOT_DIR",
    "UNREGISTERED_LABEL",
    "WorkCalendar",
    "build_calendar",
    "covered_snapshot_years",
    "fetch_holiday_calendar",
    "load_snapshot",
    "parse_notice",
]