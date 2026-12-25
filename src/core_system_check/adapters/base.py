"""取数适配层共用的内部结构。

三种取数形态（EMR 正式接口 / HIS 只读视图 / 文件投递）必须落进**同一套**内部结构，
否则跨源合并与判定内核到处要写形态分支。这里定义不可变数据类：

* :class:`ExecutionRecord` —— 病区执行记录（查房 / 会诊 / 术前讨论 / 抢救 / 危急值 …）
* :class:`DutySlot` —— 排班槽位（谁、哪天、什么级别、是不是工作日）
* :class:`OperationEvent` —— 手术事件（手术编号 / 术者 / 起止时间 / 是否急诊）

三个结构都带**来源标识**（源文件 + 行号），证据行才能回指到「出事那天的原文那一行」。

同时定义适配层协议 :class:`ExecutionAdapter` 与统一返回结构 :class:`FetchResult`：
三个取数方法一律返回「数据 + 错误清单」，**不抛异常中断整批**。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional, Protocol, runtime_checkable


def _require_non_empty(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} 必填且不得为空（实际 {value!r}）")


def _require_type(value: object, expected: type, field_name: str) -> None:
    # bool 是 int 的子类，但这里只防「把 str 当 datetime」之类的错位
    if expected is int and isinstance(value, bool):
        raise TypeError(f"{field_name} 类型必须是 {expected.__name__}，实际 {type(value).__name__}")
    if not isinstance(value, expected):
        raise TypeError(f"{field_name} 类型必须是 {expected.__name__}，实际 {type(value).__name__}")


@dataclass(frozen=True)
class ExecutionRecord:
    """一条病区执行记录。"""

    record_id: str
    inpatient_no: str
    ward_code: str
    record_type: str
    occurred_at: datetime
    staff_id: str
    staff_name: str
    staff_title: str
    text: str
    source_file: str
    source_line: int
    #: 时间是否精确到分钟。CS-R09（抢救记录 6 小时内入病历）要求分钟精度，
    #: 只到小时或只到天的记录对该条款不可判定，但不影响 CS-R01 这类按日计次的条款。
    minute_precision: bool = True
    #: 语义待判标记：正文含计划性表述（如「拟明日查房」），是否构成一次真实执行
    #: 交由 CS-R14 语义通道判定，规则不猜。
    needs_semantic: bool = False
    semantic_hint: str = ""
    # -- 任务 28/29：结构化补充字段（金标准 input.records / 接口响应携带） --------
    # 全部为可选字段，默认 None / 空 = 该形态未交付此数据；算子层只消费内部结构，
    # 缺数据时按各条款口径判「不可判定」并说明缺项，绝不填默认值。
    #: 是否急会诊（CS-R06 / CS-R07 的归属依据；None = 未交付，归属不明不猜）。
    is_urgent: Optional[bool] = None
    #: 会诊请求发出时刻（CS-R06 / CS-R07 时限起点）。
    requested_at: Optional[datetime] = None
    #: 急会诊到位时刻（CS-R06 时限终点）。
    arrived_at: Optional[datetime] = None
    #: 普通会诊完成时刻（CS-R07 时限终点）。
    completed_at: Optional[datetime] = None
    #: 抢救开始时刻。
    rescue_started_at: Optional[datetime] = None
    #: 抢救结束时刻（CS-R09 6 小时时限的锚点）。
    rescue_ended_at: Optional[datetime] = None
    #: 抢救记录入病历时刻（CS-R09 时限终点）。
    charted_at: Optional[datetime] = None
    #: 抢救主持人工号（CS-R09 / CS-R13）。
    host_staff_id: str = ""
    #: 电子签名人（CS-R09 要求存在；CS-R13 要求与主持人一致）。
    signed_by: str = ""
    #: 参与人工号列表（术前讨论 / 疑难病例讨论）。
    participants: tuple[str, ...] = ()
    #: 参与人职称映射 {staff_id: 职称}（CS-R08 计数口径；缺某人工号 = 职称未登记）。
    participant_titles: dict[str, str] = field(default_factory=dict)
    #: 术前讨论是否形成结论段（CS-R11；None = 未交付）。
    has_conclusion: Optional[bool] = None
    #: 术前讨论结论是否已归档入病历（CS-R11；None = 未交付）。
    in_chart: Optional[bool] = None
    #: 危急值处置人（CS-R12 三要素之「人员」）。
    handled_by: str = ""
    #: 危急值处置时间（CS-R12 三要素之「时间」，要求分钟精度）。
    handled_at: Optional[datetime] = None
    #: 危急值处置内容（CS-R12 三要素之「内容」）。
    handle_note: str = ""
    #: 关联手术编号（术前讨论记录 ↔ 手术事件的连接键，CS-R10 / CS-R11）。
    operation_no: str = ""
    #: 补充时间字段的分钟精度标记 {字段名: 是否精确到分钟}。
    #: 由转换层（gold_bridge / 适配解析）按时间串实际形态填充；
    #: 键缺失 = 内部构造的记录，按分钟精度对待（与 minute_precision 缺省 True 同口径）。
    time_precision_flags: dict[str, bool] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # 必填非空校验：跨源合并键与判定主键不允许缺
        _require_non_empty(self.record_id, "record_id")
        _require_non_empty(self.ward_code, "ward_code")
        _require_type(self.occurred_at, datetime, "occurred_at")
        _require_type(self.source_line, int, "source_line")
        _require_type(self.minute_precision, bool, "minute_precision")
        if self.source_line < 0:
            raise ValueError(f"source_line 不得为负（实际 {self.source_line}）")

    @property
    def day(self) -> date:
        """自然日（跨零点归自然日）。"""
        return self.occurred_at.date()


@dataclass(frozen=True)
class DutySlot:
    """一个排班槽位。"""

    ward_code: str
    day: date
    staff_id: str
    staff_name: str
    staff_level: str
    is_workday: bool
    shift: str
    source_file: str = ""
    source_line: int = 0

    def __post_init__(self) -> None:
        # staff_id 是绑定键，必填非空；级别（staff_level）允许为空串但**不得伪造默认值**
        _require_non_empty(self.staff_id, "staff_id")
        _require_type(self.day, date, "day")
        _require_type(self.is_workday, bool, "is_workday")
        _require_type(self.source_line, int, "source_line")
        if self.source_line < 0:
            raise ValueError(f"source_line 不得为负（实际 {self.source_line}）")


@dataclass(frozen=True)
class OperationEvent:
    """一次手术事件（字段与 spec §2 ② 及金标准 input.operations 对齐）。

    ``started_at`` / ``ended_at`` 在内部结构中是 datetime；金标准与视图里的
    字符串时间由适配层解析（``file_drop.parse_time`` 同一口径）后落入。
    ``is_emergency`` 区分急诊 / 择期手术，CS-R05 术前讨论条款消费。
    """

    operation_no: str
    staff_id: str
    started_at: datetime
    ended_at: datetime
    is_emergency: bool
    #: 时间是否精确到分钟（与 ExecutionRecord.minute_precision 同语义）。
    minute_precision: bool = True
    source_file: str = ""
    source_line: int = 0

    def __post_init__(self) -> None:
        _require_non_empty(self.operation_no, "operation_no")
        _require_non_empty(self.staff_id, "staff_id")
        _require_type(self.started_at, datetime, "started_at")
        _require_type(self.ended_at, datetime, "ended_at")
        _require_type(self.is_emergency, bool, "is_emergency")
        _require_type(self.minute_precision, bool, "minute_precision")
        _require_type(self.source_line, int, "source_line")
        if self.ended_at < self.started_at:
            raise ValueError(
                f"ended_at（{self.ended_at}）不得早于 started_at（{self.started_at}）"
            )

@dataclass(frozen=True)
class RowError:
    """一行数据的解析错误。

    坏行**不丢弃**：它进错误清单，带行号与原因码，计入批次摘要「解析失败 N 行」。
    """

    source_file: str
    line_no: int
    code: str
    detail: str
    raw: str = ""

    def as_row(self) -> dict:
        return {
            "source_file": self.source_file,
            "line_no": self.line_no,
            "code": self.code,
            "detail": self.detail,
            "raw": self.raw[:200],
        }


@dataclass
class ParseResult:
    """一次取数的产物：正常记录 + 错误清单 + 摘要。"""

    records: list[ExecutionRecord] = field(default_factory=list)
    errors: list[RowError] = field(default_factory=list)
    total_lines: int = 0
    encoding: str = ""
    source_file: str = ""

    @property
    def failed_lines(self) -> int:
        return len(self.errors)

    def summary(self) -> dict:
        return {
            "source_file": self.source_file,
            "encoding": self.encoding,
            "total_lines": self.total_lines,
            "ok_lines": len(self.records),
            "failed_lines": self.failed_lines,
        }


# ---------------------------------------------------------------------------
# 适配协议（任务 22）：三方法固定签名，统一返回「数据 + 错误清单」。
# ---------------------------------------------------------------------------

# 数据种类标识（FetchResult.kind）
KIND_RECORDS = "records"
KIND_DUTY_SLOTS = "duty_slots"
KIND_OPERATIONS = "operations"


@dataclass
class FetchResult:
    """适配层一次取数的统一返回结构。

    与 :class:`ParseResult`（单文件解析产物）不同，这是**协议级**返回：
    数据 + 错误清单一起交付，绝不以抛异常的方式中断整批。

    * ``carried_over=True`` —— 本次取数失败，数据是**上一次成功结果**的沿用
      （批次摘要须显示「沿用上次结果」，并给重试入口：再次调用 fetch 即重试）。
    * ``partial_failure=True`` —— 部分行 / 部分能力缺失（如缺列降级），
      受影响条款清单见 ``affected_clauses``。
    """

    kind: str
    data: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    #: 来源标识：文件路径或接口端点，错误行回指用
    source_file: str = ""
    #: 取数失败时沿用了上一次成功结果
    carried_over: bool = False
    #: 部分失败（坏行隔离 / 能力缺失降级）
    partial_failure: bool = False
    #: 受影响的条款码清单（能力降级时由 capability 模块填）
    affected_clauses: tuple = ()

    @property
    def failed_lines(self) -> int:
        return len(self.errors)

    def summary(self) -> dict:
        text = "沿用上次结果" if self.carried_over else ""
        return {
            "kind": self.kind,
            "source_file": self.source_file,
            "ok_count": len(self.data),
            "failed_lines": self.failed_lines,
            "carried_over": self.carried_over,
            "carried_over_text": text,
            "partial_failure": self.partial_failure,
            "affected_clauses": list(self.affected_clauses),
        }


@runtime_checkable
class ExecutionAdapter(Protocol):
    """取数适配器协议（结构化：实现三方法即合规，不要求继承）。

    三个方法**签名固定**：

    * ``fetch_records(ward_code, period)`` —— 病区执行记录（跨源合并键 record_id）
    * ``fetch_duty_slots(ward_code, period)`` —— 排班槽位（对齐键 ward+date+shift）
    * ``fetch_operations(period_start, period_end)`` —— 手术事件（对齐键 operation_no）

    一律返回 :class:`FetchResult`（数据 + 错误清单），不抛异常中断整批；
    形态确实不提供某类数据时，返回带 ``E_SOURCE_UNSUPPORTED`` 错误的空结果。
    """

    def fetch_records(self, ward_code: str, period: str) -> FetchResult:
        """拉取一个病区一个期间的执行记录。"""
        ...

    def fetch_duty_slots(self, ward_code: str, period: str) -> FetchResult:
        """拉取一个病区一个期间的排班槽位。"""
        ...

    def fetch_operations(self, period_start: datetime, period_end: datetime) -> FetchResult:
        """拉取一个时间区间内（:from, :to 口径）的手术事件。"""
        ...
