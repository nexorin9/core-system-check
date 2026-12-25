"""单年度工作日历口径数据结构与版本计算。

版本纪律（任务 17 第 4 步）：**日历内容变化即升版本**（内容 sha256 短哈希 +
生效年度，如 ``cal-2026-a1b2c3d4``）；**同内容重载版本不变**——因此摘要只对
「年度 + 放假日集合 + 调休上班日集合」计算，检索日期 / 抓取时刻不参与，
保证同一份通知无论何时重抓、live 还是快照载入，版本一致、可复现。
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass
from typing import Iterable, Optional


def _to_dates(items: Optional[Iterable[object]]) -> tuple[dt.date, ...]:
    """把日期集合归一为「排序去重的 date 元组」（稳定序列化，供摘要与区间查询）。"""
    seen: set[dt.date] = set()
    for item in items or ():
        if isinstance(item, dt.datetime):
            seen.add(item.date())
        elif isinstance(item, dt.date):
            seen.add(item)
        elif isinstance(item, str):
            seen.add(dt.date.fromisoformat(item.strip()))
        else:
            raise TypeError(f"日历日期必须是 date / ISO 字符串，实际为 {type(item).__name__}")
    return tuple(sorted(seen))


@dataclass(frozen=True)
class CalendarData:
    """单年度工作日历口径：法定节假日放假日 + 调休上班日。

    判定规则（与 CS-R01「工作日查房 ≥2 次」/ CS-R02「非工作日 ≥1 次」口径一致）：

    * 落在 ``holidays`` → 非工作日（False），即使原本是周一到周五（如春节法定假）；
    * 落在 ``workdays_adjusted``（调休上班日）→ 工作日（True），即使原本是周六日
      ——**调休上班日不得误判为非工作日**，这是本数据基座存在的理由；
    * 其余 → 周一到周五为工作日、周六日为非工作日。
    """

    year: int
    holidays: tuple[dt.date, ...]
    workdays_adjusted: tuple[dt.date, ...]
    source_doc: str
    source_org: str
    source_url: str = ""
    published_on: Optional[dt.date] = None
    retrieved_at: Optional[dt.date] = None
    #: True = 来自仓库内置离线快照（断网兜底），False = 来自公开来源抓取。
    #: 该标记随数据返回，供判定行 / 批次摘要消费（「口径来自离线快照」）。
    snapshot: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "holidays", _to_dates(self.holidays))
        object.__setattr__(self, "workdays_adjusted", _to_dates(self.workdays_adjusted))
        overlap = sorted(set(self.holidays) & set(self.workdays_adjusted))
        if overlap:
            raise ValueError(
                f"{self.year} 年日历口径自相矛盾：放假与调休上班重叠 {overlap}"
            )

    def is_holiday(self, day: dt.date) -> bool:
        return day in self.holidays

    def is_adjusted_workday(self, day: dt.date) -> bool:
        return day in self.workdays_adjusted

    def is_workday(self, day: dt.date) -> bool:
        if day in self.holidays:
            return False
        if day in self.workdays_adjusted:
            return True
        return day.weekday() < 5

    @property
    def content_digest(self) -> str:
        """内容 sha256（完整十六进制）。只有日期安排参与摘要。"""
        canonical = (
            f"{self.year}"
            f"|H:{','.join(d.isoformat() for d in self.holidays)}"
            f"|W:{','.join(d.isoformat() for d in self.workdays_adjusted)}"
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @property
    def version(self) -> str:
        """calendar_version：``cal-<生效年度>-<内容 sha256 前 8 位>``。"""
        return f"cal-{self.year}-{self.content_digest[:8]}"

    def registration(self) -> dict:
        """可复现登记信息：随判定行 / 批次落库，供 M-C 判定内核与批次摘要消费。"""
        return {
            "year": self.year,
            "calendar_version": self.version,
            "content_digest": self.content_digest,
            "source": "snapshot" if self.snapshot else "live",
            "source_doc": self.source_doc,
            "source_org": self.source_org,
            "source_url": self.source_url,
            "published_on": self.published_on.isoformat() if self.published_on else None,
            "retrieved_at": self.retrieved_at.isoformat() if self.retrieved_at else None,
            "holiday_count": len(self.holidays),
            "adjusted_workday_count": len(self.workdays_adjusted),
        }