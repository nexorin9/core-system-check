"""日历模块错误码与抓取异常。

纪律：抓取失败必须区分「网络不可达 / 超时 / 页面结构变化」三类错误码分别抛出，
各带一句中文处置提示（直接可贴工单）；不吞异常、不静默降级。降级决策由上层
:func:`core_system_check.calendars.build_calendar` 做出，且结果带「口径来自离线快照」
标记随数据返回。

本模块经 :func:`core_system_check.errors.register_error_codes` 登记扩展错误码，
**不直接修改** ``errors.py`` 的基础表（基础表由另一代理扩展）。
"""

from __future__ import annotations

from core_system_check.errors import ErrorCode, register_error_codes

E_CAL_NET_UNREACHABLE = "E_CAL_NET_UNREACHABLE"
E_CAL_TIMEOUT = "E_CAL_TIMEOUT"
E_CAL_PAGE_CHANGED = "E_CAL_PAGE_CHANGED"
E_CAL_YEAR_UNCOVERED = "E_CAL_YEAR_UNCOVERED"

CAL_ERROR_CODES: tuple[ErrorCode, ...] = (
    ErrorCode(
        code=E_CAL_NET_UNREACHABLE,
        meaning="公开日历源网络不可达（DNS 失败 / 连接被拒 / 出口不通）",
        action="检查取数机外网出口与代理设置；网络恢复后重新抓取并登记 calendar_version，期间批次按离线快照口径标注",
    ),
    ErrorCode(
        code=E_CAL_TIMEOUT,
        meaning="公开日历源请求超时",
        action="调大抓取超时或错峰重试；仍超时则改用仓库内置离线快照，并在批次标「口径来自离线快照」",
    ),
    ErrorCode(
        code=E_CAL_PAGE_CHANGED,
        meaning="公开日历源页面结构变化或内容缺失，无法解析节假日与调休上班日",
        action="人工核对 gov.cn 通知原文，更新解析规则或内置快照后重新登记版本；不得拿旧页面硬解析",
    ),
    ErrorCode(
        code=E_CAL_YEAR_UNCOVERED,
        meaning="该年度无已登记的日历口径（官方通知来源未登记且离线快照未覆盖）",
        action="待国务院办公厅发布该年度节假日安排通知后抓取登记；未覆盖年份的日期查询返回「口径未登记」，不猜",
    ),
)

register_error_codes(CAL_ERROR_CODES)


class CalendarFetchError(Exception):
    """日历抓取 / 快照失败：按错误码分类（见 :data:`CAL_ERROR_CODES`）。"""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}{'：' + detail if detail else ''}")