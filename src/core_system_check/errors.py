"""统一错误码表。

错误码是现场排障的关键：连不上、无权限、字段缺失、编码错、坏行……必须可区分，
不能都塌成「读取失败」。每条错误码带一句中文处置提示，直接贴进工单即可用。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ErrorCode:
    """一条错误码：代码 + 说明 + 处置提示。"""

    code: str
    meaning: str
    action: str


def _c(code: str, meaning: str, action: str) -> ErrorCode:
    return ErrorCode(code=code, meaning=meaning, action=action)


ERROR_CODES: tuple[ErrorCode, ...] = (
    _c("E_FILE_NOT_FOUND", "取数文件不存在或路径不可读", "确认投递目录与文件名，核对病区/期间编码"),
    _c("E_ENCODING", "文件编码既不是 UTF-8 也不是 GB18030", "让信息科另存为 UTF-8 或 GB18030 后重新投递"),
    _c("E_NO_HEADER", "未找到可识别的表头行", "确认导出模板是否被改动，首行应为「病区编码 / 记录编号 / …」"),
    _c("E_UNKNOWN_COLUMN", "表头缺少必填列", "补齐缺列后重新导出；缺列不做默认值兜底"),
    _c("E_PARSE_MISSING_COLUMN", "该行字段数少于表头列数", "按表头行号核对原始导出，确认该行是否被截断"),
    _c("E_PARSE_EXTRA_COLUMN", "该行字段数多于表头列数", "按表头行号核对原始导出，确认是否多写了逗号"),
    _c("E_PARSE_EMPTY_FIELD", "必填字段为空", "补齐该字段；空值不做默认值兜底"),
    _c("E_PARSE_BAD_TIME", "时间字段格式无法解析", "按源系统时间格式导出（如 YYYY-MM-DD HH:MM）"),
    _c("E_PARSE_BAD_BOOL", "布尔字段取值不是「是 / 否」", "统一为「是 / 否」或 Y / N"),
    _c("E_DUPLICATE_RECORD_ID", "同一记录编号在文件内重复出现", "按记录编号去重后重新投递"),
    _c("E_ROSTER_MISSING", "该日该医师无排班记录，工作日口径无法确定", "补排班表，或将该日整体标为待人工"),
    _c("E_BELOW_THRESHOLD", "观察次数未达条款阈值，判定不达标", "核对当日执行记录，确认是否漏记或确实未执行"),
    _c("E_CLAUSE_NOT_APPLICABLE", "该条款对当日不适用", "无需处理，导出中单列不计入达成率"),
    _c("E_SEMANTIC_PENDING", "该记录是否构成一次真实执行需语义判定，规则不猜", "由语义通道或质控员人工判定后再确认"),
    _c("E_THRESHOLD_UNRESOLVED", "条款目录未登记该条阈值", "补齐条款目录后重跑，缺阈值不猜"),
    _c("E_RULE_SET_UNKNOWN", "请求的规则集版本不存在", "核对 --rule-set 取值或更新条款目录"),
    _c("E_OPERATOR_UNREGISTERED", "条款引用了未注册的判定算子", "核对条款目录 operator 字段"),
    # -- 任务 22：网络 / 权限 / HTTP 类错误码（适配层底座） -------------------------
    _c("E_NET_UNREACHABLE", "连不上目标服务（网络不可达 / 域名解析失败 / 连接被拒）", "核对网络与服务地址，确认防火墙与代理设置后重试"),
    _c("E_NO_PERMISSION", "院内只读账号无该数据的权限（权限语义，非网络故障）", "向信息科申请对应只读权限，账号授权到位后重新取数"),
    _c("E_FIELD_MISSING", "响应缺少必填字段", "核对接口字段规范，请对端补齐缺失字段后重新下发"),
    _c("E_HTTP_401", "HTTP 401：凭据位未配或令牌失效", "检查 EMR_API_TOKEN / QC_API_TOKEN 环境变量，更新凭据后重试"),
    _c("E_HTTP_403", "HTTP 403：已通过认证但无该资源访问权限", "确认账号已被授权访问该接口与该病区，必要时补授权"),
    _c("E_HTTP_404", "HTTP 404：请求的资源不存在（病区代码错、路径错等）", "核对病区代码与接口路径，更正后重新取数"),
    _c("E_HTTP_5XX", "HTTP 5xx：服务端内部错误", "稍后重试；持续出现请联系接口厂商并附批次时间"),
    _c("E_HTTP_BAD_STATUS", "HTTP 状态码未列于失败路径表（非 2xx 且非 401/403/404/5xx）", "核对接口实际响应，更新适配层失败路径映射"),
    _c("E_TIMEOUT", "请求超时", "检查网络与对端负载，持续超时可调大超时后重试"),
    _c("E_TIMEOUT_CONNECT", "连接阶段超时（建连未完成）", "检查网络可达性与服务端监听状态后重试"),
    _c("E_TIMEOUT_READ", "读取响应超时（已建连未读完）", "对端响应慢，稍后重试或调大读取超时"),
    # -- 任务 23：HIS Oracle 只读视图 ----------------------------------------------
    _c("E_DB_UNREACHABLE", "连不上 HIS 数据库（网络 / DSN 错误 / 监听未起）", "核对 HIS_DB_DSN 与网络，确认监听与防火墙后重试"),
    _c("E_DB_NO_PERMISSION", "数据库账号无 EXECUTE / 查询权限（ORA-00942 / ORA-01031 语义）", "向 DBA 为只读账号申请相关视图 / 包的执行权限"),
    _c("E_DB_FIELD_MISSING", "数据库视图返回字段与期望不符（被厂商改名等）", "核对视图字段规范；缺字段不猜，请厂商恢复字段名后重新取数"),
    _c("E_DB_DRIVER_MISSING", "运行环境未安装 Oracle 驱动 oracledb", "在执行机安装 oracledb（python -m pip install oracledb）或改用已装驱动的机器"),
    # 注：E_ENTITY_CONFLICT / E_ENTITY_UNBOUND（任务 24 binding.py）经
    # register_error_codes() 在模块导入时登记，不占基础表，避免多模块并行改同一张表。
    # -- 任务 25：列级能力探测 ------------------------------------------------------
    _c("E_CAPABILITY_MISSING", "列级能力缺失：当前取数形态拿不到条款所需数据（缺列 / 缺时间精度 / 缺数据源）", "不猜不填默认；补数据源或将相关条款整体转待人工"),
    # -- 任务 26 / 适配协议：形态不提供某类数据 -------------------------------------
    _c("E_SOURCE_UNSUPPORTED", "当前取数形态不提供该类数据", "改用能提供该数据的取数形态（文件投递 / 正式接口 / 数据库视图）"),
)

_BY_CODE = {item.code: item for item in ERROR_CODES}

#: 模块级扩展错误码（各子模块自带错误码的登记入口，避免多模块并行修改同一张表）。
#: 经 :func:`register_error_codes` 登记后，meaning() / action() / all_codes() 同样可见。
_EXTENDED: list[ErrorCode] = []


def register_error_codes(codes: tuple[ErrorCode, ...] | list[ErrorCode]) -> None:
    """登记扩展错误码。重复码直接报错（不静默覆盖）。"""
    for item in codes:
        if not isinstance(item, ErrorCode):
            raise TypeError(f"登记项必须是 ErrorCode，实际为 {type(item).__name__}")
        if not item.code or not item.meaning or not item.action:
            raise ValueError(f"错误码 {item.code!r} 的 code / meaning / action 均不得为空")
        if item.code in _BY_CODE:
            raise KeyError(f"重复登记的错误码: {item.code}")
        _EXTENDED.append(item)
        _BY_CODE[item.code] = item


class IngestError(Exception):
    """取数 / 解析阶段的致命错误（整批不可用）。"""

    def __init__(self, code: str, detail: str = "") -> None:
        if code not in _BY_CODE:
            raise KeyError(f"未登记的错误码: {code}")
        self.code = code
        self.detail = detail
        super().__init__(f"{code} {_BY_CODE[code].meaning}{('：' + detail) if detail else ''}")

    @property
    def action(self) -> str:
        return _BY_CODE[self.code].action


def meaning(code: str) -> str:
    """错误码的中文说明。"""
    return _BY_CODE[code].meaning


def action(code: str) -> str:
    """错误码的处置提示。"""
    return _BY_CODE[code].action


def all_codes() -> tuple[str, ...]:
    """全部已登记错误码（基础表 + 模块级扩展）。"""
    return tuple(item.code for item in ERROR_CODES) + tuple(item.code for item in _EXTENDED)
