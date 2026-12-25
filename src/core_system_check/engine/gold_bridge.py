"""金标准 input 形态 → 内部结构的转换桥（任务 8 ``run_case`` 的入口，任务 9 对拍复用）。

``run_case(case_input)`` 吃的是金标准 ``input`` 形态::

    {ward_code, period, records[], duty_slots[], operations[], exemption?}

其中 ``records[]`` 除通用字段外还携带结构化补充字段（requested_at / arrived_at /
completed_at / rescue_started_at / rescue_ended_at / charted_at / host_staff_id /
signed_by / participants / participant_titles / has_conclusion / in_chart /
handled_by / handled_at / handle_note / is_urgent / operation_no）。本模块把它们
转换进 :class:`~core_system_check.adapters.base.ExecutionRecord` 的可选扩展字段
（任务 28 的取舍：**在 adapters/base.py 给 ExecutionRecord 增加可选字段**，而不是
让算子层去读裸 dict —— 算子层只消费内部结构，三条取数路落进同一套结构）。

转换纪律：

* 时间解析与 ``adapters/file_drop.parse_time`` **同一口径**（返回分钟精度标记）；
  补充时间的精度标记写入 ``time_precision_flags``（CS-R09 / CS-R12 消费）；
* **缺项不猜**：记录级关键字段（记录编号 / 病区编码 / 记录类型 / 发生时间）缺失 →
  转换拒判（:class:`ConversionRejection`，由流水线解析节点落成拒判行，
  金标准 S7-001 / S7-006 / S2-012 同此纪律）；排班「是否工作日」为空 → 槽位拒收
  （该组随后按 E_ROSTER_MISSING 待人工，金标准 S3-011）；
* 布尔字段只认真正的 true / false；其他形态按「未交付」（None）处理。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Optional

from core_system_check.adapters.base import DutySlot, ExecutionRecord, OperationEvent
from core_system_check.adapters.file_drop import parse_time

#: 转换来源标识（证据行回指用：金标准输入没有物理文件，用 case_input 占位）。
DEFAULT_SOURCE_FILE = "case_input"

#: 记录级必需的时间补充字段（精度标记进 time_precision_flags）。
_TIME_FIELDS = (
    "requested_at",
    "arrived_at",
    "completed_at",
    "rescue_started_at",
    "rescue_ended_at",
    "charted_at",
    "handled_at",
)


@dataclass(frozen=True)
class ConversionRejection:
    """一条转换拒判（解析节点消费，落成拒判行，不进规则节点）。"""

    raw: dict
    reason_code: str
    detail: str
    source_line: int = 0
    #: 记录编号（能取到就带上，供冲突清单 / 对拍回指）。
    record_id: str = ""

    def describe(self) -> str:
        rid = self.record_id or f"第 {self.source_line} 行"
        return f"记录 {rid} 转换拒判：{self.detail}"


@dataclass
class CaseInputConversion:
    """一次 case_input 转换的完整产物。"""

    ward_code: str = ""
    period: str = ""
    records: list[ExecutionRecord] = field(default_factory=list)
    slot_rejections: list[ConversionRejection] = field(default_factory=list)
    duty_slots: list[DutySlot] = field(default_factory=list)
    operations: list[OperationEvent] = field(default_factory=list)
    operation_rejections: list[ConversionRejection] = field(default_factory=list)
    record_rejections: list[ConversionRejection] = field(default_factory=list)
    #: 批次豁免原始条目（None = 未附豁免申请；合法性由流水线经 selectors 校验）。
    exemption: Any = None


def _as_bool(value: Any) -> Optional[bool]:
    """只认真正的布尔；其他形态（含空串 / None / 数字）一律「未交付」。"""
    return value if isinstance(value, bool) else None


def _parse_time_field(raw: Any) -> tuple[Optional[dt.datetime], Optional[bool]]:
    """(时间值, 分钟精度)。缺失 / 空串 / 无法解析 → (None, None)（不猜）。"""
    text = str(raw if raw is not None else "").strip()
    if not text:
        return None, None
    try:
        value, precise = parse_time(text)
    except ValueError:
        return None, None
    return value, precise


def record_from_gold_dict(
    raw: dict,
    source_file: str = DEFAULT_SOURCE_FILE,
    source_line: int = 0,
) -> tuple[Optional[ExecutionRecord], Optional[ConversionRejection]]:
    """一条金标准记录 dict → ExecutionRecord（或转换拒判）。"""
    record_id = str(raw.get("record_id") or "").strip()
    ward_code = str(raw.get("ward_code") or "").strip()
    record_type = str(raw.get("record_type") or "").strip()

    missing: list[str] = []
    if not record_id:
        missing.append("缺记录编号（跨源合并键，必填）")
    if not ward_code:
        missing.append("缺病区编码（无法归属病区，不得默认塞进当前批次病区）")
    if not record_type:
        missing.append("缺记录类型（无法归类判定条款，不得按正文关键词直接归类）")
    occurred_at, occurred_precise = _parse_time_field(raw.get("occurred_at"))
    if occurred_at is None:
        missing.append("缺发生时间（无法归属自然日，不得拿导出日期顶替）")
    if missing:
        return None, ConversionRejection(
            raw=raw,
            reason_code="E_RECORD_UNATTRIBUTABLE",
            detail="；".join(missing),
            source_line=source_line,
            record_id=record_id,
        )

    precision_flags: dict[str, bool] = {}
    time_values: dict[str, Optional[dt.datetime]] = {}
    for name in _TIME_FIELDS:
        value, precise = _parse_time_field(raw.get(name))
        time_values[name] = value
        if value is not None and precise is not None:
            precision_flags[name] = precise

    participants_raw = raw.get("participants") or []
    participants = tuple(
        str(item).strip() for item in participants_raw if str(item or "").strip()
    ) if isinstance(participants_raw, (list, tuple)) else ()
    titles_raw = raw.get("participant_titles") or {}
    participant_titles = (
        {str(k): str(v) for k, v in titles_raw.items()} if isinstance(titles_raw, dict) else {}
    )

    record = ExecutionRecord(
        record_id=record_id,
        inpatient_no=str(raw.get("inpatient_no") or "").strip(),
        ward_code=ward_code,
        record_type=record_type,
        occurred_at=occurred_at,
        staff_id=str(raw.get("staff_id") or "").strip(),
        staff_name=str(raw.get("staff_name") or "").strip(),
        staff_title=str(raw.get("staff_title") or "").strip(),
        text=str(raw.get("text") or ""),
        source_file=source_file,
        source_line=source_line,
        minute_precision=bool(occurred_precise) if occurred_precise is not None else True,
        # 计划性表述：与 file_drop 同一套标记词表（PLAN_MARKERS），
        # 命中 → needs_semantic，次数不计入、交语义通道判定（规则不猜）。
        needs_semantic=bool(_plan_marker(str(raw.get("text") or ""))),
        semantic_hint=_plan_marker(str(raw.get("text") or "")),
        is_urgent=_as_bool(raw.get("is_urgent")),
        requested_at=time_values["requested_at"],
        arrived_at=time_values["arrived_at"],
        completed_at=time_values["completed_at"],
        rescue_started_at=time_values["rescue_started_at"],
        rescue_ended_at=time_values["rescue_ended_at"],
        charted_at=time_values["charted_at"],
        host_staff_id=str(raw.get("host_staff_id") or "").strip(),
        signed_by=str(raw.get("signed_by") or "").strip(),
        participants=participants,
        participant_titles=participant_titles,
        has_conclusion=_as_bool(raw.get("has_conclusion")),
        in_chart=_as_bool(raw.get("in_chart")),
        handled_by=str(raw.get("handled_by") or "").strip(),
        handled_at=time_values["handled_at"],
        handle_note=str(raw.get("handle_note") or "").strip(),
        operation_no=str(raw.get("operation_no") or "").strip(),
        time_precision_flags=precision_flags,
    )
    return record, None


def _plan_marker(text: str) -> str:
    """计划性表述标记（与 adapters/file_drop.PLAN_MARKERS 同词表同口径）。"""
    from core_system_check.adapters.file_drop import PLAN_MARKERS

    for marker in PLAN_MARKERS:
        if marker in text:
            return marker
    return ""


def slot_from_gold_dict(
    raw: dict,
    ward_code_default: str = "",
    source_file: str = DEFAULT_SOURCE_FILE,
    source_line: int = 0,
) -> tuple[Optional[DutySlot], Optional[ConversionRejection]]:
    """一条金标准排班槽位 → DutySlot（或拒收）。

    「是否工作日」为空 → 拒收该槽位（口径未登记）：该组随后由日频次算子按
    ``E_ROSTER_MISSING`` 待人工，**不按缺省值补成工作日或非工作日**（S3-011）。
    """
    day_raw = str(raw.get("day") or "").strip()
    staff_id = str(raw.get("staff_id") or "").strip()
    missing: list[str] = []
    try:
        day = dt.date.fromisoformat(day_raw) if day_raw else None
    except ValueError:
        day = None
    if day is None:
        missing.append(f"排班日期无法解析：{day_raw!r}")
    if not staff_id:
        missing.append("排班缺工号（绑定键，必填）")
    is_workday = _as_bool(raw.get("is_workday"))
    if is_workday is None:
        missing.append("排班「是否工作日」为空 —— 工作日口径未登记，不做默认值兜底")
    if missing:
        # 仅「是否工作日」缺失 → 布尔口径错；其余关键字段缺失 → 空字段。
        code = "E_PARSE_BAD_BOOL" if (is_workday is None and day is not None and staff_id) else "E_PARSE_EMPTY_FIELD"
        return None, ConversionRejection(
            raw=raw,
            reason_code=code,
            detail="；".join(missing),
            source_line=source_line,
        )
    slot = DutySlot(
        ward_code=str(raw.get("ward_code") or ward_code_default).strip(),
        day=day,
        staff_id=staff_id,
        staff_name=str(raw.get("staff_name") or "").strip(),
        staff_level=str(raw.get("staff_level") or "").strip(),
        is_workday=is_workday,
        shift=str(raw.get("shift") or "").strip(),
        source_file=source_file,
        source_line=source_line,
    )
    return slot, None


def operation_from_gold_dict(
    raw: dict,
    source_file: str = DEFAULT_SOURCE_FILE,
    source_line: int = 0,
) -> tuple[Optional[OperationEvent], Optional[ConversionRejection]]:
    """一条金标准手术事件 → OperationEvent（或拒收）。"""
    operation_no = str(raw.get("operation_no") or "").strip()
    staff_id = str(raw.get("staff_id") or "").strip()
    started, started_precise = _parse_time_field(raw.get("started_at"))
    ended, ended_precise = _parse_time_field(raw.get("ended_at"))
    is_emergency = _as_bool(raw.get("is_emergency"))
    missing: list[str] = []
    if not operation_no:
        missing.append("手术缺编号（对齐键，必填）")
    if not staff_id:
        missing.append("手术缺术者工号（必填）")
    if started is None or ended is None:
        missing.append("手术起止时间缺失或无法解析")
    if is_emergency is None:
        missing.append("手术「是否急诊」未交付（急诊 / 择期口径不明，不猜）")
    if not missing and ended < started:
        missing.append("手术结束时间早于开始时间（时间序异常）")
    if missing:
        return None, ConversionRejection(
            raw=raw,
            reason_code="E_FIELD_MISSING",
            detail="；".join(missing),
            source_line=source_line,
            record_id=operation_no,
        )
    minute_precision = True
    if started_precise is False or ended_precise is False:
        minute_precision = False
    operation = OperationEvent(
        operation_no=operation_no,
        staff_id=staff_id,
        started_at=started,
        ended_at=ended,
        is_emergency=is_emergency,
        minute_precision=minute_precision,
        source_file=source_file,
        source_line=source_line,
    )
    return operation, None


def convert_case_input(
    case_input: dict,
    source_file: str = DEFAULT_SOURCE_FILE,
) -> CaseInputConversion:
    """整份 case_input → 内部结构（记录 / 排班 / 手术 + 逐类拒判清单）。"""
    conversion = CaseInputConversion(
        ward_code=str(case_input.get("ward_code") or "").strip(),
        period=str(case_input.get("period") or "").strip(),
        exemption=case_input.get("exemption"),
    )
    for index, raw in enumerate(case_input.get("records") or [], start=1):
        record, rejection = record_from_gold_dict(raw, source_file, index)
        if record is not None:
            conversion.records.append(record)
        if rejection is not None:
            conversion.record_rejections.append(rejection)
    for index, raw in enumerate(case_input.get("duty_slots") or [], start=1):
        slot, rejection = slot_from_gold_dict(raw, conversion.ward_code, source_file, index)
        if slot is not None:
            conversion.duty_slots.append(slot)
        if rejection is not None:
            conversion.slot_rejections.append(rejection)
    for index, raw in enumerate(case_input.get("operations") or [], start=1):
        operation, rejection = operation_from_gold_dict(raw, source_file, index)
        if operation is not None:
            conversion.operations.append(operation)
        if rejection is not None:
            conversion.operation_rejections.append(rejection)
    return conversion