"""公开工作日历抓取：国务院办公厅节假日安排通知 → 法定节假日 + 调休上班日。

口径来源（spec.md §7 第六形态）：工作日历不是院内业务数据，来自**国务院办公厅
每年发布的节假日安排通知**（含调休上班日）。本模块抓取公开来源并解析为
:class:`~core_system_check.calendars.model.CalendarData`（来源标记 ``live``）。

纪律：

* 抓取失败按「网络不可达 / 超时 / 页面结构变化」三类错误码区分抛出
  （:mod:`core_system_check.calendars.errors`），**不吞异常、不静默降级**；
  降级决策由 :func:`~core_system_check.calendars.build_calendar` 做出并打标记。
* **测试不得真联网**：注入传输层替身（任何带 ``get(url) -> str`` 的对象即可）。
* 只抓已登记核对过官方原文的年份；未登记年份抛 ``E_CAL_YEAR_UNCOVERED``，
  查询侧返回「口径未登记」，绝不猜。
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Optional

from .errors import (
    E_CAL_NET_UNREACHABLE,
    E_CAL_PAGE_CHANGED,
    E_CAL_TIMEOUT,
    E_CAL_YEAR_UNCOVERED,
    CalendarFetchError,
)
from .model import CalendarData


@dataclass(frozen=True)
class NoticeSource:
    """一个年度的官方通知来源登记（文号 / 机关 / 原文地址 / 成文日期）。"""

    doc: str
    org: str
    title: str
    url: str
    published_on: dt.date


#: 已登记并逐一核对过原文的官方通知来源。
#:
#: 核对记录（检索日期 2026-12-22）：
#:
#: * 2025 年：国办发明电〔2024〕12 号，2024-11-12 发布。原文见中国政府网
#:   <https://www.gov.cn/zhengce/zhengceku/202411/content_6986383.htm>；
#:   国务院公报 2024 年第 33 号 <https://www.gov.cn/gongbao/2024/issue_11726/202411/content_6989767.html>。
#:   春节 1 月 28 日（除夕）至 2 月 4 日放假 8 天，1 月 26 日（周日）、2 月 8 日（周六）上班；
#:   国庆中秋 10 月 1 日至 8 日放假 8 天，9 月 28 日（周日）、10 月 11 日（周六）上班。
#: * 2026 年：国办发明电〔2025〕7 号，2025-11-04 发布。原文见中国政府网
#:   <https://www.gov.cn/zhengce/content/202511/content_7047090.htm>；
#:   国务院公报 2025 年第 32 号 <https://www.gov.cn/gongbao/2025/issue_12406/202511/content_7048922.html>；
#:   人民日报 / 光明网等转载与本登记一致。
#:
#: 其余年份（含 2024 及更早、2027 及以后）未在本轮核对范围内，**不入快照**；
#: 对应日期查询返回「口径未登记」。
SOURCE_REGISTRY: dict[int, NoticeSource] = {
    2025: NoticeSource(
        doc="国办发明电〔2024〕12号",
        org="国务院办公厅",
        title="国务院办公厅关于2025年部分节假日安排的通知",
        url="https://www.gov.cn/zhengce/zhengceku/202411/content_6986383.htm",
        published_on=dt.date(2024, 11, 12),
    ),
    2026: NoticeSource(
        doc="国办发明电〔2025〕7号",
        org="国务院办公厅",
        title="国务院办公厅关于2026年部分节假日安排的通知",
        url="https://www.gov.cn/zhengce/content/202511/content_7047090.htm",
        published_on=dt.date(2025, 11, 4),
    ),
}


class HttpTransport:
    """默认传输层：HTTP GET（urllib，标准库，无第三方依赖）。

    把底层异常映射为三类抓取错误码；页面返回 200 但结构不符的情形由
    :func:`parse_notice` 判定为 ``E_CAL_PAGE_CHANGED``。
    """

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout

    def get(self, url: str) -> str:
        import urllib.error
        import urllib.request

        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:  # HTTPError 是 URLError 子类，必须先判
            raise CalendarFetchError(E_CAL_PAGE_CHANGED, f"HTTP {exc.code}：{url}") from exc
        except (TimeoutError,) as exc:
            raise CalendarFetchError(E_CAL_TIMEOUT, f"请求超时（{self.timeout}s）：{url}") from exc
        except (urllib.error.URLError, ConnectionError, OSError) as exc:
            raise CalendarFetchError(E_CAL_NET_UNREACHABLE, f"网络不可达：{exc}") from exc
        return raw.decode("utf-8", errors="replace")


# ---------------------------------------------------------------------------
# 通知文本解析：只认「M月D日（周X）…放假…」与「…上班。」的公文句式。
# ---------------------------------------------------------------------------

#: 放假区间：「1月1日（周四）至3日（周六）放假调休」/「1月28日（农历除夕、周二）至2月4日（…）放假调休」
_RANGE_RE = re.compile(r"(\d{1,2})月(\d{1,2})日[^。]*?至(?:(\d{1,2})月)?(\d{1,2})日[^。]*?放假")
#: 单日放假（无「至」）：「1月1日（周三）放假1天，不调休」
_SINGLE_RE = re.compile(r"(\d{1,2})月(\d{1,2})日[（(]周[一二三四五六日天][）)]放假")
#: 调休上班日 token：「1月4日（周日）上班」「2月14日（周六）、2月28日（周六）上班」
_WORK_TOKEN_RE = re.compile(r"(?:(\d{1,2})月)?(\d{1,2})日[（(]周[一二三四五六日天][）)]")


def _strip_markup(text: str) -> str:
    """HTML / 纯文本统一为可读文本（gov.cn 页面含标签，测试夹具可用纯文本）。"""
    if "<" in text and ">" in text:
        text = re.sub(r"<[^>]+>", " ", text)
    return text.replace("\u3000", " ")


def parse_notice(year: int, page_text: str, source: NoticeSource) -> CalendarData:
    """把节假日安排通知页面（HTML 或纯文本）解析为 :class:`CalendarData`。

    页面缺少预期结构（年度标记 / 节假日条款）时抛 ``E_CAL_PAGE_CHANGED``——
    「页面结构变化」必须与「网络不可达」「超时」可区分，不能塌成一个笼统错误。
    """
    text = _strip_markup(page_text)
    if f"{year}年" not in text or "节假日安排" not in text:
        raise CalendarFetchError(
            E_CAL_PAGE_CHANGED,
            f"页面未出现 {year} 年节假日安排关键内容，疑似页面迁移或模板结构变化",
        )

    holidays: set[dt.date] = set()
    for match in _RANGE_RE.finditer(text):
        start_month, start_day, end_month_raw, end_day = (
            int(g) if g is not None else None for g in match.groups()
        )
        end_month = end_month_raw if end_month_raw is not None else start_month
        if end_month < start_month:  # 跨年区间（12 月→1 月）本解析暂不支持，显式报错不猜
            raise CalendarFetchError(
                E_CAL_PAGE_CHANGED, f"解析到跨年放假区间 {match.group(0)!r}，无法确定归属年度"
            )
        try:
            first = dt.date(year, start_month, start_day)
            last = dt.date(year, end_month, end_day)
        except ValueError as exc:
            raise CalendarFetchError(E_CAL_PAGE_CHANGED, f"非法放假日期 {match.group(0)!r}：{exc}") from exc
        if (last - first).days > 31:
            raise CalendarFetchError(E_CAL_PAGE_CHANGED, f"异常长的放假区间 {match.group(0)!r}")
        cursor = first
        while cursor <= last:
            holidays.add(cursor)
            cursor += dt.timedelta(days=1)
    for match in _SINGLE_RE.finditer(text):
        month, day = int(match.group(1)), int(match.group(2))
        try:
            holidays.add(dt.date(year, month, day))
        except ValueError as exc:
            raise CalendarFetchError(E_CAL_PAGE_CHANGED, f"非法放假日 {match.group(0)!r}：{exc}") from exc
    if not holidays:
        raise CalendarFetchError(E_CAL_PAGE_CHANGED, "未解析到任何放假日，页面结构可能已变化")

    adjusted: set[dt.date] = set()
    last_month: Optional[int] = None
    for sentence in text.split("。"):
        if "上班" not in sentence:
            continue
        for match in _WORK_TOKEN_RE.finditer(sentence):
            month_raw, day_raw = match.groups()
            month = int(month_raw) if month_raw else last_month
            if month is None:
                raise CalendarFetchError(
                    E_CAL_PAGE_CHANGED, f"调休上班日缺月份且无可继承上下文：{match.group(0)!r}"
                )
            last_month = int(month_raw) if month_raw else month
            try:
                adjusted.add(dt.date(year, month, int(day_raw)))
            except ValueError as exc:
                raise CalendarFetchError(E_CAL_PAGE_CHANGED, f"非法调休上班日 {match.group(0)!r}：{exc}") from exc

    return CalendarData(
        year=year,
        holidays=holidays,
        workdays_adjusted=adjusted,
        source_doc=source.doc,
        source_org=source.org,
        source_url=source.url,
        published_on=source.published_on,
        retrieved_at=dt.date.today(),
        snapshot=False,
    )


def fetch_holiday_calendar(year: int, transport: Optional[object] = None) -> CalendarData:
    """抓取并解析指定年度的法定节假日与调休上班日（来源标记 ``live``）。

    :param year: 生效年度。
    :param transport: 传输层替身（带 ``get(url) -> str``）；缺省走 HTTP。
        **测试必须注入替身，不得真联网。**
    :raises CalendarFetchError: ``E_CAL_NET_UNREACHABLE`` / ``E_CAL_TIMEOUT`` /
        ``E_CAL_PAGE_CHANGED`` / ``E_CAL_YEAR_UNCOVERED``。异常不吞、不静默降级。
    """
    source = SOURCE_REGISTRY.get(year)
    if source is None:
        raise CalendarFetchError(
            E_CAL_YEAR_UNCOVERED,
            f"{year} 年官方通知来源未登记（本轮未核对到原文），口径不猜；"
            f"待国务院办公厅发布后补充 SOURCE_REGISTRY 与离线快照",
        )
    tp = transport if transport is not None else HttpTransport()
    try:
        page = tp.get(source.url)
    except CalendarFetchError:
        raise
    except TimeoutError as exc:
        raise CalendarFetchError(E_CAL_TIMEOUT, f"请求超时：{source.url}（{exc}）") from exc
    except (ConnectionError, OSError) as exc:
        raise CalendarFetchError(E_CAL_NET_UNREACHABLE, f"网络不可达：{source.url}（{exc}）") from exc
    return parse_notice(year, page, source)