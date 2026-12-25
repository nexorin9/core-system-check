"""任务 17 测试：公开工作日历抓取 + 断网兜底快照 + calendar_version 登记。

三条路径各自断言：

1. **正常年**：快照与官方通知口径一致；春节调休上班日 ``is_workday`` 必须为 True
   （反直觉情形，不得误判为非工作日）；法定假日即使落在周一到周五也是 False。
2. **跨年**：12 月末→1 月初的区间查询跨两个年度口径，版本各自可查。
3. **无网络**：抓取失败按三类错误码区分；显式 offline 或抓取失败都走快照并带
   「口径来自离线快照」标记；未覆盖年份返回「口径未登记」（None），不猜。

纪律：**测试不真联网**——抓取路径一律注入传输层替身（仅测试数据层）。
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from core_system_check import errors as error_table
from core_system_check.calendars import (
    OFFLINE_SNAPSHOT_LABEL,
    SOURCE_LIVE,
    SOURCE_SNAPSHOT,
    UNREGISTERED_LABEL,
    CalendarData,
    CalendarFetchError,
    WorkCalendar,
    build_calendar,
    covered_snapshot_years,
    fetch_holiday_calendar,
    load_snapshot,
)
from core_system_check.calendars.fetch import SOURCE_REGISTRY, parse_notice

# ---------------------------------------------------------------------------
# 测试夹具：国务院办公厅关于2026年部分节假日安排的通知原文（纯文本）。
# 来源：gov.cn（国办发明电〔2025〕7号，2025-11-04），检索日期 2026-12-22；
# 仅作为解析器的离线测试数据，测试不得据此真联网。
# ---------------------------------------------------------------------------
NOTICE_2026_TEXT = """国务院办公厅关于2026年部分节假日安排的通知
各省、自治区、直辖市人民政府，国务院各部委、各直属机构：
经国务院批准，现将2026年元旦、春节、清明节、劳动节、端午节、中秋节和国庆节放假调休日期的具体安排通知如下。
一、元旦：1月1日（周四）至3日（周六）放假调休，共3天。1月4日（周日）上班。
二、春节：2月15日（农历腊月二十八、周日）至23日（农历正月初七、周一）放假调休，共9天。2月14日（周六）、2月28日（周六）上班。
三、清明节：4月4日（周六）至6日（周一）放假，共3天。
四、劳动节：5月1日（周五）至5日（周二）放假调休，共5天。5月9日（周六）上班。
五、端午节：6月19日（周五）至21日（周日）放假，共3天。
六、中秋节：9月25日（周五）至27日（周日）放假，共3天。
七、国庆节：10月1日（周四）至7日（周三）放假调休，共7天。9月20日（周日）、10月10日（周六）上班。
鼓励单位和个人结合落实带薪年休假等制度，实际形成较长假期，推动错峰出行。
国务院办公厅
2025年11月4日
"""

# 国务院办公厅关于2025年部分节假日安排的通知原文（纯文本）。
# 来源：gov.cn（国办发明电〔2024〕12号，2024-11-12），检索日期 2026-12-22。
NOTICE_2025_TEXT = """国务院办公厅关于2025年部分节假日安排的通知
各省、自治区、直辖市人民政府，国务院各部委、各直属机构：
经党中央、国务院批准，根据2024年11月修订的《全国年节及纪念日放假办法》，自2025年1月1日起，全体公民放假的假日增加2天，其中春节、劳动节各增加1天。据此对放假调休原则作进一步优化完善，除个别特殊情形外，春节自农历除夕起放假调休8天，国庆节自10月1日起放假调休7天，劳动节放假调休5天，元旦、清明节、端午节、中秋节分别放假调休或连休3天（如逢周三则只在当日放假），国庆节放假如逢中秋节则合并放假8天。
按照上述原则，现将2025年元旦、春节、清明节、劳动节、端午节、中秋节和国庆节放假调休日期的具体安排通知如下。
一、元旦：1月1日（周三）放假1天，不调休。
二、春节：1月28日（农历除夕、周二）至2月4日（农历正月初七、周二）放假调休，共8天。1月26日（周日）、2月8日（周六）上班。
三、清明节：4月4日（周五）至6日（周日）放假，共3天。
四、劳动节：5月1日（周四）至5日（周一）放假调休，共5天。4月27日（周日）上班。
五、端午节：5月31日（周六）至6月2日（周一）放假，共3天。
六、国庆节、中秋节：10月1日（周三）至8日（周三）放假调休，共8天。9月28日（周日）、10月11日（周六）上班。
节假日期间，各地区、各部门要妥善安排好值班和安全、保卫、疫情防控等工作，遇有重大突发事件，要按规定及时报告并妥善处置，确保人民群众祥和平安度过节日假期。
国务院办公厅
2024年11月12日
"""

NOTICE_TEXTS = {2025: NOTICE_2025_TEXT, 2026: NOTICE_2026_TEXT}

HOLIDAYS_2026 = {
    # 元旦 3 天
    dt.date(2026, 1, 1), dt.date(2026, 1, 2), dt.date(2026, 1, 3),
    # 春节 9 天
    dt.date(2026, 2, 15), dt.date(2026, 2, 16), dt.date(2026, 2, 17),
    dt.date(2026, 2, 18), dt.date(2026, 2, 19), dt.date(2026, 2, 20),
    dt.date(2026, 2, 21), dt.date(2026, 2, 22), dt.date(2026, 2, 23),
    # 清明 3 天
    dt.date(2026, 4, 4), dt.date(2026, 4, 5), dt.date(2026, 4, 6),
    # 劳动 5 天
    dt.date(2026, 5, 1), dt.date(2026, 5, 2), dt.date(2026, 5, 3),
    dt.date(2026, 5, 4), dt.date(2026, 5, 5),
    # 端午 3 天
    dt.date(2026, 6, 19), dt.date(2026, 6, 20), dt.date(2026, 6, 21),
    # 中秋 3 天
    dt.date(2026, 9, 25), dt.date(2026, 9, 26), dt.date(2026, 9, 27),
    # 国庆 7 天
    dt.date(2026, 10, 1), dt.date(2026, 10, 2), dt.date(2026, 10, 3),
    dt.date(2026, 10, 4), dt.date(2026, 10, 5), dt.date(2026, 10, 6),
    dt.date(2026, 10, 7),
}

ADJUSTED_2026 = {
    dt.date(2026, 1, 4),   # 周日
    dt.date(2026, 2, 14),  # 周六
    dt.date(2026, 2, 28),  # 周六
    dt.date(2026, 5, 9),   # 周六
    dt.date(2026, 9, 20),  # 周日
    dt.date(2026, 10, 10), # 周六
}


class FakeTransport:
    """传输层替身：按注入行为返回页面或抛出底层异常（模拟真实传输层形态）。"""

    def __init__(self, behavior):
        self.behavior = behavior
        self.requested_urls: list[str] = []

    def get(self, url: str) -> str:
        self.requested_urls.append(url)
        if isinstance(self.behavior, Exception):
            raise self.behavior
        return self.behavior


@pytest.fixture(scope="module")
def cal_2026() -> WorkCalendar:
    return build_calendar([2026], offline=True)


@pytest.fixture(scope="module")
def cal_2025_2026() -> WorkCalendar:
    return build_calendar([2025, 2026], offline=True)


# ---------------------------------------------------------------------------
# 路径一：正常年（快照口径 = 官方通知；调休上班日不得误判）
# ---------------------------------------------------------------------------


def test_snapshot_2026_matches_official_notice(cal_2026):
    """2026 快照逐日落位：来源文号 / 发布机关 / 生效年度 / 检索日期齐备。"""
    entry = cal_2026.entry(2026)
    assert entry is not None
    assert set(entry.holidays) == HOLIDAYS_2026
    assert set(entry.workdays_adjusted) == ADJUSTED_2026
    assert entry.source_doc == "国办发明电〔2025〕7号"
    assert entry.source_org == "国务院办公厅"
    assert entry.published_on == dt.date(2025, 11, 4)
    assert entry.retrieved_at is not None  # 检索日期已登记
    assert entry.snapshot is True


def test_snapshot_2025_matches_official_notice(cal_2025_2026):
    """2025 快照与核对基准一致：春节 1/28–2/4 放 8 天、1/26 与 2/8 上班；
    国庆中秋 10/1–8 放 8 天、9/28 与 10/11 上班。"""
    entry = cal_2025_2026.entry(2025)
    assert entry is not None
    assert entry.source_doc == "国办发明电〔2024〕12号"
    spring_festival = {dt.date(2025, 1, 28) + dt.timedelta(days=i) for i in range(8)}
    assert spring_festival <= set(entry.holidays)
    national_day = {dt.date(2025, 10, 1) + dt.timedelta(days=i) for i in range(8)}
    assert national_day <= set(entry.holidays)
    assert cal_2025_2026.is_workday(dt.date(2025, 1, 26)) is True   # 周日调休上班
    assert cal_2025_2026.is_workday(dt.date(2025, 2, 8)) is True    # 周六调休上班
    assert cal_2025_2026.is_workday(dt.date(2025, 1, 28)) is False  # 除夕放假
    assert cal_2025_2026.is_workday(dt.date(2025, 9, 28)) is True   # 周日调休上班
    assert cal_2025_2026.is_workday(dt.date(2025, 10, 11)) is True  # 周六调休上班
    assert cal_2025_2026.is_workday(dt.date(2025, 10, 4)) is False  # 国庆假期内


def test_adjusted_workday_is_never_misjudged(cal_2026):
    """春节调休上班日（周六）is_workday 必须为 True；普通周末仍为非工作日。"""
    for day in ADJUSTED_2026:
        assert day.weekday() >= 5, f"测试前提：调休上班日应原本就是周末 {day}"
        assert cal_2026.is_workday(day) is True, f"{day} 是调休上班日，不得误判为非工作日"
        assert cal_2026.is_adjusted_workday(day) is True
    # 对照组：非调休的周六日仍是非工作日
    assert cal_2026.is_workday(dt.date(2026, 3, 7)) is False   # 周六
    assert cal_2026.is_workday(dt.date(2026, 3, 8)) is False   # 周日
    # 法定假日即使落在工作日也是非工作日（清明 4/6 周一）
    assert cal_2026.is_workday(dt.date(2026, 4, 6)) is False
    # 普通工作日
    assert cal_2026.is_workday(dt.date(2026, 3, 3)) is True    # 周二


def test_gold_s3_dates_are_consistent(cal_2026):
    """快照与金标准 S3（2026-04）的日期口径自洽：
    4/4、4/6 非工作日（清明假期），4/11、4/12 为周末非工作日。"""
    assert cal_2026.is_workday(dt.date(2026, 4, 1)) is True
    assert cal_2026.is_workday(dt.date(2026, 4, 4)) is False
    assert cal_2026.is_workday(dt.date(2026, 4, 6)) is False
    assert cal_2026.is_workday(dt.date(2026, 4, 11)) is False
    assert cal_2026.is_workday(dt.date(2026, 4, 12)) is False


def test_fetch_live_parses_notice_and_version_matches_snapshot():
    """注入替身返回 2026 通知原文：解析结果与快照口径一致；
    同一口径内容 → live 与 snapshot 版本一致（版本认口径不认传输方式）。"""
    data = fetch_holiday_calendar(2026, transport=FakeTransport(NOTICE_2026_TEXT))
    assert data.snapshot is False
    assert set(data.holidays) == HOLIDAYS_2026
    assert set(data.workdays_adjusted) == ADJUSTED_2026
    snapshot_data = load_snapshot(2026)
    assert data.version == snapshot_data.version
    assert data.version.startswith("cal-2026-")
    assert len(data.version.rsplit("-", 1)[-1]) == 8


# ---------------------------------------------------------------------------
# 路径二：跨年（12 月末 → 1 月初）
# ---------------------------------------------------------------------------


def test_cross_year_period_query(cal_2025_2026):
    """2025-12-29 → 2026-01-06 区间：工作日 / 假日 / 调休 / 未登记四类查询都跨年度正确。"""
    start, end = dt.date(2025, 12, 29), dt.date(2026, 1, 6)
    workdays = cal_2025_2026.workdays_in(start, end)
    holidays = cal_2025_2026.holidays_in(start, end)
    adjusted = cal_2025_2026.adjusted_workdays_in(start, end)
    uncovered = cal_2025_2026.uncovered_dates_in(start, end)
    # 2025-12-29/30/31 是周一到周三工作日；2026-01-04（周日）调休上班；
    # 2026-01-05/06 是周一周二工作日；1/1–1/3 元旦假期除外
    assert workdays == [
        dt.date(2025, 12, 29), dt.date(2025, 12, 30), dt.date(2025, 12, 31),
        dt.date(2026, 1, 4), dt.date(2026, 1, 5), dt.date(2026, 1, 6),
    ]
    # 元旦假期 1/1–1/3 为非工作日
    assert holidays == [dt.date(2026, 1, 1), dt.date(2026, 1, 2), dt.date(2026, 1, 3)]
    assert adjusted == [dt.date(2026, 1, 4)]
    assert uncovered == []
    # 两个年度的版本都可查且格式一致
    for year in (2025, 2026):
        version = cal_2025_2026.version_for(year)
        assert version and version.startswith(f"cal-{year}-")
    # 区间查询不混版本：各年度查询互不串扰
    assert cal_2025_2026.is_workday(dt.date(2025, 12, 29)) is True
    assert cal_2025_2026.is_workday(dt.date(2026, 1, 2)) is False


# ---------------------------------------------------------------------------
# 路径三：无网络（三类错误码 + 快照兜底 + 口径未登记）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("behavior", "expected_code"),
    [
        (ConnectionRefusedError("connection refused"), "E_CAL_NET_UNREACHABLE"),
        (TimeoutError("timed out"), "E_CAL_TIMEOUT"),
    ],
)
def test_fetch_failure_error_codes(behavior, expected_code):
    """网络不可达 / 超时：按错误码区分抛出，不吞异常。"""
    with pytest.raises(CalendarFetchError) as excinfo:
        fetch_holiday_calendar(2026, transport=FakeTransport(behavior))
    assert excinfo.value.code == expected_code
    assert expected_code in error_table.all_codes()
    assert error_table.meaning(expected_code)
    assert error_table.action(expected_code)


def test_fetch_page_changed_error_code():
    """页面结构变化（200 但内容不是通知）：第三类错误码，与前两类可区分。"""
    garbage = "<html><body><h1>页面已迁移</h1><p>请稍后重试</p></body></html>"
    with pytest.raises(CalendarFetchError) as excinfo:
        fetch_holiday_calendar(2026, transport=FakeTransport(garbage))
    assert excinfo.value.code == "E_CAL_PAGE_CHANGED"


def test_fetch_unregistered_year_raises_not_guess():
    """未登记年份：抛 E_CAL_YEAR_UNCOVERED，绝不猜一份日历出来。"""
    with pytest.raises(CalendarFetchError) as excinfo:
        fetch_holiday_calendar(2027)
    assert excinfo.value.code == "E_CAL_YEAR_UNCOVERED"
    assert 2027 not in SOURCE_REGISTRY


def test_offline_mode_uses_snapshot_with_label(cal_2026):
    """显式 offline：走快照 + 「口径来自离线快照」标记，口径查询仍正确。"""
    assert cal_2026.source_for(2026) == SOURCE_SNAPSHOT
    assert cal_2026.label_for(2026) == OFFLINE_SNAPSHOT_LABEL
    assert cal_2026.label_for(2026) == "口径来自离线快照"
    assert cal_2026.fetch_failures == ()
    assert cal_2026.is_workday(dt.date(2026, 2, 14)) is True


def test_network_failure_falls_back_to_snapshot_with_marker():
    """抓取失败自动降级快照：标记随数据返回，失败原因可见（不静默）。"""
    cal = build_calendar(2026, transport=FakeTransport(TimeoutError("net down")))
    assert cal.source_for(2026) == SOURCE_SNAPSHOT
    assert cal.label_for(2026) == OFFLINE_SNAPSHOT_LABEL
    assert len(cal.fetch_failures) == 1
    year, code, detail = cal.fetch_failures[0]
    assert (year, code) == (2026, "E_CAL_TIMEOUT")
    assert detail
    assert cal.is_workday(dt.date(2026, 2, 16)) is False  # 降级后口径仍可用


def test_uncovered_year_returns_none(cal_2025_2026):
    """未覆盖年度（2027）：is_workday → None（口径未登记），不是 False 也不是猜。"""
    cal = build_calendar([2025, 2026, 2027], offline=True)
    assert cal.is_workday(dt.date(2027, 5, 1)) is None
    assert cal.source_for(2027) is None
    assert cal.label_for(2027) == UNREGISTERED_LABEL == "口径未登记"
    assert cal.version_for(2027) is None
    assert dt.date(2027, 5, 1) in cal.uncovered_dates_in(dt.date(2027, 1, 1), dt.date(2027, 12, 31))
    assert 2027 not in cal.covered_years
    # 失败记录里能看到「快照未覆盖」，批次摘要可解释为什么是未登记
    codes = [code for _, code, _ in cal.fetch_failures]
    assert "E_CAL_YEAR_UNCOVERED" in codes


def test_snapshot_coverage_is_2025_and_2026():
    """快照覆盖范围如实登记：只落能核对到官方原文的年份。"""
    assert covered_snapshot_years() == (2025, 2026)


# ---------------------------------------------------------------------------
# calendar_version 登记：同内容重载不变、内容变化即升版本、可复现
# ---------------------------------------------------------------------------


def test_version_stable_for_same_content_and_changes_with_content():
    """同内容重载版本不变；日历内容改动后版本递增（不同）且可复现。"""
    base = dict(
        year=2026,
        holidays=sorted(HOLIDAYS_2026),
        workdays_adjusted=sorted(ADJUSTED_2026),
        source_doc="国办发明电〔2025〕7号",
        source_org="国务院办公厅",
    )
    first = CalendarData(**base)
    reload_same = load_snapshot(2026)
    reload_again = load_snapshot(2026)
    assert first.version == reload_same.version == reload_again.version

    # 内容变化：多一天调休上班 → 版本必须变
    changed = CalendarData(**{**base, "workdays_adjusted": sorted(ADJUSTED_2026 | {dt.date(2026, 3, 1)})})
    assert changed.version != first.version
    # 变化可复现：同样改动再算一次，版本一致
    changed_again = CalendarData(
        **{**base, "workdays_adjusted": sorted(ADJUSTED_2026 | {dt.date(2026, 3, 1)})}
    )
    assert changed.version == changed_again.version
    # 检索日期不参与摘要：今天重抓同一通知，版本不变
    older = CalendarData(**{**base, "retrieved_at": dt.date(2020, 1, 1)})
    assert older.version == first.version


def test_registration_is_reproducible_and_json_serializable(cal_2025_2026):
    """版本字符串 + 来源登记构成可复现登记（任务 19/30 落库消费形态）。"""
    reg = cal_2025_2026.registration()
    text = json.dumps(reg, ensure_ascii=False)  # 不抛异常即 JSON 可序列化
    assert reg["covered_years"] == [2025, 2026]
    for year in ("2025", "2026"):
        entry = reg["years"][year]
        assert entry["calendar_version"].startswith(f"cal-{year}-")
        assert entry["source"] == SOURCE_SNAPSHOT
        assert entry["source_doc"]
        assert entry["source_url"].startswith("https://www.gov.cn/")
    assert text


@pytest.mark.parametrize("year", [2025, 2026])
def test_parse_notice_source_registry_covers_snapshot_years(year):
    """来源登记与快照覆盖一致：每个快照年度都有已核对的官方通知来源；
    用登记来源解析通知原文，结果必须与快照口径一致（防快照与登记漂移）。"""
    assert year in SOURCE_REGISTRY
    assert year in NOTICE_TEXTS
    source = SOURCE_REGISTRY[year]
    assert source.doc and source.url.startswith("https://www.gov.cn/")
    parsed = parse_notice(year, NOTICE_TEXTS[year], source)
    snapshot_data = load_snapshot(year)
    assert set(parsed.holidays) == set(snapshot_data.holidays)
    assert set(parsed.workdays_adjusted) == set(snapshot_data.workdays_adjusted)
    assert parsed.version == snapshot_data.version  # 同口径 → 同版本