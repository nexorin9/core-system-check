"""判定内核（M-C）自有原因码登记（任务 27–32）。

判定行的 ``reason_code`` 与取数错误码共用 :mod:`core_system_check.errors` 的
登记表，但**判定口径类原因码由引擎各模块自行登记**（``register_error_codes``），
不改 ``errors.py`` 的基础表 —— 与 ``clauses/binding.py``、``adapters/binding.py``
同一做法：多代理并行时各管各的码，避免改同一张表冲突。

本模块集中登记判定内核使用的扩展码；各引擎模块（operators / merge / calendar /
pipeline）导入即用。码的 meaning / action 都是中文处置提示，可直接贴工单。

已有码不重复登记：

* 基础表（errors.py）：E_ROSTER_MISSING / E_BELOW_THRESHOLD / E_SEMANTIC_PENDING /
  E_THRESHOLD_UNRESOLVED / E_DUPLICATE_RECORD_ID / E_CAPABILITY_MISSING /
  E_FIELD_MISSING 等；
* adapters/binding.py：E_ENTITY_CONFLICT / E_ENTITY_UNBOUND；
* clauses/selectors.py：E_EXEMPT_NO_REASON / E_EXEMPT_MALFORMED。
"""

from __future__ import annotations

from core_system_check.errors import ErrorCode, all_codes, register_error_codes


def _c(code: str, meaning: str, action: str) -> ErrorCode:
    return ErrorCode(code=code, meaning=meaning, action=action)


#: 错误码字面量（业务代码只引用常量，不散写字符串；与 semantics/errors.py 同做法）。
E_CALENDAR_UNREGISTERED = "E_CALENDAR_UNREGISTERED"
E_LEVEL_UNREGISTERED = "E_LEVEL_UNREGISTERED"
E_SOURCE_CONFLICT = "E_SOURCE_CONFLICT"
E_CROSS_WARD_PROXY = "E_CROSS_WARD_PROXY"
E_TIME_FIELD_MISSING = "E_TIME_FIELD_MISSING"
E_MINUTE_PRECISION_MISSING = "E_MINUTE_PRECISION_MISSING"
E_SIGNATURE_MISSING = "E_SIGNATURE_MISSING"
E_SIGNATURE_MISMATCH = "E_SIGNATURE_MISMATCH"
E_NEGATIVE_TIME_DELTA = "E_NEGATIVE_TIME_DELTA"
E_DEADLINE_EXCEEDED = "E_DEADLINE_EXCEEDED"
E_PARTICIPANTS_MISSING = "E_PARTICIPANTS_MISSING"
E_VALUE_MISSING = "E_VALUE_MISSING"
E_ELEMENT_MISSING = "E_ELEMENT_MISSING"
E_PREOP_DISCUSSION_MISSING = "E_PREOP_DISCUSSION_MISSING"
E_SURGEON_NOT_PARTICIPATED = "E_SURGEON_NOT_PARTICIPATED"
E_SURGEON_ROUND_NOT_FOUND = "E_SURGEON_ROUND_NOT_FOUND"
E_RECORD_UNATTRIBUTABLE = "E_RECORD_UNATTRIBUTABLE"
E_RECORD_TYPE_REJECTED = "E_RECORD_TYPE_REJECTED"
E_SEMANTIC_UNAVAILABLE = "E_SEMANTIC_UNAVAILABLE"
E_SEMANTIC_INVALID_OUTPUT = "E_SEMANTIC_INVALID_OUTPUT"


ENGINE_REASON_CODES: tuple[ErrorCode, ...] = (
    # -- 任务 30：工作日历口径 -------------------------------------------------
    _c(
        E_CALENDAR_UNREGISTERED,
        "工作日历口径未登记：日历版本缺失或该日期所在年度不在日历覆盖范围",
        "补登记该年度日历口径（build_calendar / 快照）后重跑；不得按默认工作日处理",
    ),
    # -- 任务 29：级别映射口径 -------------------------------------------------
    _c(
        E_LEVEL_UNREGISTERED,
        "医师查房级别口径未登记：排班 staff_level 缺失或取值不在级别映射表内",
        "在排班表补齐「级别」列并核对取值（高/中/低）后重跑；不按最低级别兜底",
    ),
    # -- 任务 31：跨源合并冲突 ---------------------------------------------------
    _c(
        E_SOURCE_CONFLICT,
        "口径冲突：同一记录编号在不同来源（或同来源重复行）的字段取值不一致",
        "按「接口为准、文件补缺」核对两侧原文，质控员确认哪一条是真的后重跑；不择一、不静默取一边",
    ),
    _c(
        E_CROSS_WARD_PROXY,
        "实体冲突（跨科室代管）：记录工号不在该病区当日排班内，且登记在其他病区/人员台账",
        "跨科室代管是否计入本病区频次由质控科认定；拒判进冲突清单，人工核对后重跑",
    ),
    # -- 任务 28：时限算子 -------------------------------------------------------
    _c(
        E_TIME_FIELD_MISSING,
        "时限判定缺必需时间：条款所需的起点/终点时刻未交付（缺哪项在判定行参数里说明）",
        "请科室补录该时刻后重跑；不得拿其他时间顶替（如用记录创建时间顶完成时间）",
    ),
    _c(
        E_MINUTE_PRECISION_MISSING,
        "时间精度不足：条款要求分钟精度，相关时刻只写到小时或天",
        "补录分钟位时间后重跑；不按整点猜测分钟位",
    ),
    _c(
        E_SIGNATURE_MISSING,
        "抢救主持人电子签名缺失：签字栏为空，签了没有无法判断",
        "人工核实签名状态；未补签前该条待人工，不直接判不达标（可能尚未补签）",
    ),
    _c(
        E_SIGNATURE_MISMATCH,
        "签署人与主持人不一致：电子签名存在，但签名人不是主持抢救的人员",
        "核对抢救主持人与签字记录；由主持人本人审核签字或人工说明",
    ),
    _c(
        E_NEGATIVE_TIME_DELTA,
        "时间序异常：目标时刻早于基准时刻（如到位早于请求发出）",
        "核对源系统时间戳是否录反；异常样本拒判交人工，不按负时限计算",
    ),
    _c(
        E_DEADLINE_EXCEEDED,
        "超出时限：实际用时大于条款阈值（恰好等于阈值按制度口径判达标）",
        "核对执行时间线，确认超时原因；属临床事实的须人工说明与补记",
    ),
    # -- 任务 29：参与人 / 要素 / 存在性算子 ---------------------------------------
    _c(
        E_PARTICIPANTS_MISSING,
        "参与人列表缺失或为空：讨论/手术记录的参与人数据未交付",
        "补录参与人名单后重跑；数据缺口不猜",
    ),
    _c(
        E_VALUE_MISSING,
        "判定所需的字段值未交付（与「交付了但为空」不同：空串按缺失判不达标）",
        "核对取数形态是否提供该字段；缺字段不填默认值",
    ),
    _c(
        E_ELEMENT_MISSING,
        "要素缺失：条款要求的关键要素（人员/时间/内容/结论段等）未登记",
        "按文书规范补录缺失要素；系统可自动提示补录（fixability=auto 的条款）",
    ),
    _c(
        E_PREOP_DISCUSSION_MISSING,
        "非急诊手术未见对应的术前讨论记录",
        "核实术前讨论是否实施并补录记录；讨论不能自动「补出」，须人工核实",
    ),
    _c(
        E_SURGEON_NOT_PARTICIPATED,
        "术者未参加术前讨论：讨论记录存在，但参与人名单里没有手术台账上的术者",
        "核对参与人登记；术者必须参加术前讨论（制度原文），人工说明缺席原因",
    ),
    _c(
        E_SURGEON_ROUND_NOT_FOUND,
        "术后 24 小时内未见术者本人的查房记录",
        "核实术者是否亲自查房并补记；查房是临床动作，系统只能计数",
    ),
    # -- 任务 8：流水线拒判 / 语义降级 ----------------------------------------------
    _c(
        E_RECORD_UNATTRIBUTABLE,
        "记录无法归属判定：缺病区编码 / 记录类型 / 发生时间 / 记录编号等关键项（解析节点拒判）",
        "退回科室补齐关键项后重新投递；不默认塞进当前批次病区",
    ),
    _c(
        E_RECORD_TYPE_REJECTED,
        "记录类型不构成本条款的执行（如会诊申请单只有申请栏，未回填会诊意见与到位情况）",
        "该类记录不得当作执行记录计数；退回科室补齐执行内容后重投",
    ),
    _c(
        E_SEMANTIC_UNAVAILABLE,
        "语义通道未配置或不可达：CS-R14 语义判定整体降级为待人工（降级批标记）",
        "配置 MODEL_* 凭据位后重跑语义节点；降级期间不产出任何自动结论",
    ),
    _c(
        E_SEMANTIC_INVALID_OUTPUT,
        "语义判定输出不合规：结论取值不在「达标/不达标/待人工」之内或结构缺字段",
        "按语义通道 schema 核对模型输出；不合规即拒收，该条待人工",
    ),
)

try:
    register_error_codes(ENGINE_REASON_CODES)
except KeyError:
    # 幂等：本模块被重复导入（或他处已登记同码）时不重复登记。
    missing = [c.code for c in ENGINE_REASON_CODES if c.code not in all_codes()]
    if missing:
        raise


#: 引擎自有码清单（doctor / 测试可核对登记完整性）。
ENGINE_REASON_CODE_LIST: tuple[str, ...] = tuple(item.code for item in ENGINE_REASON_CODES)
