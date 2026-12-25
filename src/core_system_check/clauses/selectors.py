"""分层选择器：院级默认 → 科室覆盖 → 单批次豁免（任务 20 · M-A）。

条款口径不是一刀切：院级默认（``catalog.yaml``）是基线，科室可就近覆盖
（``overrides.yaml``，按 ``ward_code`` 键控），单个批次还可对某条款**豁免**
（本期不适用）。后层覆盖前层，每条生效口径记录来源层 ``hospital / ward / batch``。

**豁免是质控现场的真实动作，但绝不能成为漏查的暗门**：

* 豁免必须留理由 —— 缺 reason / reason 空白 / 仅为「其他」等无信息量文本 → 拒绝，
  给明确错误码 :data:`EXEMPT_ERROR_CODES` 中的 ``E_EXEMPT_NO_REASON``（带中文处置提示）；
* 豁免条目**不计入达成率分子**，单列「本期豁免」（verdict 用金标准已用的 ``本期豁免``），
  在导出、统计与审计中可见 —— :func:`compliance_with_exemptions` 是分母只计已判定的统计辅助。

错误码经 :func:`core_system_check.errors.register_error_codes` 在本模块登记，不改基础表。
"""

from __future__ import annotations

import dataclasses
import pathlib
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

import yaml

from core_system_check.clauses.catalog import Catalog, Clause
from core_system_check.errors import ErrorCode, IngestError, register_error_codes
from core_system_check.gold.schema import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
)

# ---------------------------------------------------------------------------
# 本模块登记的扩展错误码
# ---------------------------------------------------------------------------


def _c(code: str, meaning: str, action: str) -> ErrorCode:
    return ErrorCode(code=code, meaning=meaning, action=action)


EXEMPT_ERROR_CODES = (
    _c(
        "E_EXEMPT_NO_REASON",
        "批次豁免缺少有信息量的理由",
        "写明该条款本期为何不适用（如「急诊手术按制度豁免术前讨论」），空白或「其他」一律拒绝",
    ),
    _c(
        "E_EXEMPT_MALFORMED",
        "批次豁免条目结构非法",
        "豁免条目须为 {clause_code, reason} 映射，补齐条款码后重提",
    ),
    _c(
        "E_OVERRIDE_FIELD_UNKNOWN",
        "科室覆盖引用了不可覆盖的字段",
        "只可覆盖口径字段（threshold / needs / fixability / workday / level / deadline_id / "
        "min_title / check_id）；依据字段与条款身份字段不可覆盖",
    ),
    _c(
        "E_CLAUSE_NOT_IN_CATALOG",
        "条款码不在条款目录中",
        "核对条款码拼写，或先在 catalog.yaml 登记该条款",
    ),
)

register_error_codes(EXEMPT_ERROR_CODES)

# ---------------------------------------------------------------------------
# 来源层
# ---------------------------------------------------------------------------

LAYER_HOSPITAL = "hospital"
LAYER_WARD = "ward"
LAYER_BATCH = "batch"

#: 可被科室覆盖的口径字段（依据字段与条款身份字段不在其列）。
OVERRIDABLE_FIELDS = frozenset(
    {
        "threshold",
        "needs",
        "fixability",
        "workday",
        "level",
        "deadline_id",
        "min_title",
        "check_id",
    }
)

#: 无信息量的豁免理由（strip + lower 后比对）。豁免必须给出具体理由。
_UNINFORMATIVE_REASONS = frozenset(
    {
        "其他",
        "none",
        "n/a",
        "na",
        "-",
        "--",
        "同上",
        "无理由",
        "未知",
        "无",
        "未填写",
        "暂缺",
        "test",
        "tbd",
    }
)

DEFAULT_OVERRIDES_PATH = pathlib.Path(__file__).with_name("overrides.yaml")


# ---------------------------------------------------------------------------
# 豁免
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Exemption:
    """一条单批次豁免：某条款本期不适用，必须留理由。"""

    clause_code: str
    reason: str


def _exemption_fields(entry: Any) -> tuple[str, str]:
    if isinstance(entry, Exemption):
        return entry.clause_code.strip(), (entry.reason or "").strip()
    if isinstance(entry, dict):
        code = str(entry.get("clause_code", "") or "").strip()
        reason_raw = entry.get("reason")
        reason = "" if reason_raw is None else str(reason_raw).strip()
        return code, reason
    raise IngestError("E_EXEMPT_MALFORMED", f"豁免条目须为映射或 Exemption，实际为 {entry!r}")


def validate_exemption(entry: Any) -> Exemption:
    """校验单条豁免：条款码非空、理由非空且有信息量。非法即抛 ``IngestError``。"""
    code, reason = _exemption_fields(entry)
    if not code:
        raise IngestError("E_EXEMPT_MALFORMED", "豁免条目缺 clause_code（条款码）")
    if not reason:
        raise IngestError(
            "E_EXEMPT_NO_REASON", f"条款 {code} 的豁免缺 reason —— 豁免必须留理由，空白一律拒绝"
        )
    if reason.lower() in _UNINFORMATIVE_REASONS:
        raise IngestError(
            "E_EXEMPT_NO_REASON",
            f"条款 {code} 的豁免理由「{reason}」无信息量 —— 请写明本期为何不适用",
        )
    return Exemption(clause_code=code, reason=reason)


def validate_exemptions(entries: Iterable[Any]) -> list[Exemption]:
    """批量校验豁免条目，返回 :class:`Exemption` 列表（任一条非法即抛）。"""
    return [validate_exemption(entry) for entry in entries]


def format_exemptions(exemptions: Sequence[Exemption]) -> list[dict]:
    """豁免清单的可导出投影（导出 / 统计 / 审计中单列可见）。"""
    return [
        {"clause_code": item.clause_code, "reason": item.reason, "verdict": VERDICT_EXEMPT}
        for item in exemptions
    ]


# ---------------------------------------------------------------------------
# 科室覆盖
# ---------------------------------------------------------------------------


def load_ward_overrides(path: str | pathlib.Path | None = None) -> dict[str, dict[str, dict]]:
    """读取科室覆盖：``{ward_code: {clause_code: {field: value}}}``。

    文件缺失或为空 → 空映射（退回院级默认）。顶层须为 ``overrides:`` 映射
    （也兼容直接以 ward_code 为顶层键的写法）。
    """
    target = pathlib.Path(path) if path else DEFAULT_OVERRIDES_PATH
    if not target.exists():
        return {}
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise IngestError("E_UNKNOWN_COLUMN", f"科室覆盖文件顶层须为映射：{target}")
    wards = raw.get("overrides", raw)
    if not isinstance(wards, dict):
        raise IngestError("E_UNKNOWN_COLUMN", f"科室覆盖 overrides 须为映射：{target}")
    normalized: dict[str, dict[str, dict]] = {}
    for ward_code, clause_map in wards.items():
        if not isinstance(clause_map, dict):
            raise IngestError(
                "E_UNKNOWN_COLUMN", f"科室 {ward_code} 的覆盖须为 clause_code → 字段映射"
            )
        normalized[str(ward_code)] = {
            str(clause_code): dict(fields) for clause_code, fields in clause_map.items()
        }
    return normalized


def _apply_ward_override(clause: Clause, override: dict) -> Clause:
    """把科室覆盖套到院级默认条款上，返回新的 :class:`Clause`（不可变）。"""
    fields: dict[str, Any] = {}
    for key, value in override.items():
        if key not in OVERRIDABLE_FIELDS:
            raise IngestError(
                "E_OVERRIDE_FIELD_UNKNOWN",
                f"条款 {clause.clause_code} 的科室覆盖引用了不可覆盖字段「{key}」"
                f"（可覆盖：{', '.join(sorted(OVERRIDABLE_FIELDS))}）",
            )
        if key == "needs":
            if not isinstance(value, list):
                raise IngestError("E_UNKNOWN_COLUMN", f"条款 {clause.clause_code} 的 needs 覆盖须为列表")
            value = tuple(str(item) for item in value)
        fields[key] = value
    return dataclasses.replace(clause, **fields)


# ---------------------------------------------------------------------------
# 生效口径
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedClause:
    """一条条款经分层解析后的生效口径。

    ``layer`` 是生效口径的来源层（``hospital / ward / batch``，后层覆盖前层）；
    ``overrides_applied`` 记录科室层覆盖了哪些字段；``exemption`` 非空即本批次豁免。
    """

    clause_code: str
    clause: Clause
    layer: str
    overrides_applied: tuple[str, ...] = ()
    exemption: Exemption | None = None

    @property
    def is_exempt(self) -> bool:
        return self.exemption is not None

    @property
    def threshold(self) -> Any:
        return self.clause.threshold

    @property
    def needs(self) -> tuple[str, ...]:
        return self.clause.needs


class ClauseSelector:
    """分层选择器：院级默认 → 科室覆盖 → 单批次豁免。"""

    def __init__(
        self,
        catalog: Catalog,
        overrides_path: str | pathlib.Path | None = None,
        exemptions: Iterable[Any] = (),
    ) -> None:
        self.catalog = catalog
        self.ward_overrides = load_ward_overrides(overrides_path)
        self.exemptions = validate_exemptions(exemptions)
        self._exemption_by_code = {item.clause_code: item for item in self.exemptions}
        # 豁免的条款码必须能在目录里找到 —— 否则是笔误，不能默默豁免一个不存在的条款。
        for code in self._exemption_by_code:
            if catalog.get(code) is None:
                raise IngestError("E_CLAUSE_NOT_IN_CATALOG", f"豁免引用了目录外的条款：{code}")

    def resolve(self, clause_code: str, ward_code: str | None = None) -> ResolvedClause:
        """解析单条条款的生效口径（含来源层）。"""
        clause = self.catalog.get(clause_code)
        if clause is None:
            raise IngestError("E_CLAUSE_NOT_IN_CATALOG", f"条款码不在目录中：{clause_code}")

        layer = LAYER_HOSPITAL
        overrides_applied: tuple[str, ...] = ()
        effective = clause

        ward_map = self.ward_overrides.get(ward_code, {}) if ward_code else {}
        ward_override = ward_map.get(clause_code)
        if ward_override:
            effective = _apply_ward_override(clause, ward_override)
            layer = LAYER_WARD
            overrides_applied = tuple(ward_override.keys())

        exemption = self._exemption_by_code.get(clause_code)
        if exemption is not None:
            # 批次豁免是最后一层：该条款本期不适用，verdict 走「本期豁免」。
            layer = LAYER_BATCH

        return ResolvedClause(
            clause_code=clause_code,
            clause=effective,
            layer=layer,
            overrides_applied=overrides_applied,
            exemption=exemption,
        )

    def resolve_all(self, ward_code: str | None = None) -> list[ResolvedClause]:
        """解析目录内全部条款（按目录顺序）。"""
        return [self.resolve(code, ward_code) for code in self.catalog.codes]


# ---------------------------------------------------------------------------
# 统计辅助：豁免单列，分母只计已判定
# ---------------------------------------------------------------------------


def _row_code_verdict(row: Any) -> tuple[str, str]:
    if isinstance(row, dict):
        return str(row.get("clause_code", "")), str(row.get("verdict", ""))
    return str(getattr(row, "clause_code", "")), str(getattr(row, "verdict", ""))


def _exemption_code(entry: Any) -> str:
    if isinstance(entry, Exemption):
        return entry.clause_code
    if isinstance(entry, dict):
        return str(entry.get("clause_code", ""))
    return str(getattr(entry, "clause_code", str(entry)))


def compliance_with_exemptions(
    rows: Iterable[Any],
    exemptions: Iterable[Any],
) -> dict[str, dict]:
    """按条款统计达成率，豁免单列、不计入分子。

    输入判定行（带 ``clause_code`` / ``verdict``）+ 豁免清单（条款码或 :class:`Exemption`），
    返回 ``{条款码: {达标, 不达标, 待人工, 本期豁免, 已判定, rate}}``。

    口径与 :func:`core_system_check.engine.verdicts.compliance_by_clause` 一致并扩展豁免：

    * **分母只计已判定**（达标 ＋ 不达标）；
    * 待人工单列，不进分母；
    * 命中豁免清单（或结论已是「本期豁免」）的行单列为「本期豁免」，**不进分子也不进分母**。
    """
    exempt_codes = {_exemption_code(entry) for entry in exemptions}
    buckets: dict[str, dict[str, int]] = {}
    for row in rows:
        code, verdict = _row_code_verdict(row)
        if not code:
            continue
        bucket = buckets.setdefault(
            code,
            {VERDICT_PASS: 0, VERDICT_FAIL: 0, VERDICT_PENDING: 0, VERDICT_EXEMPT: 0, "decided": 0},
        )
        if code in exempt_codes or verdict == VERDICT_EXEMPT:
            bucket[VERDICT_EXEMPT] += 1
        elif verdict == VERDICT_PASS:
            bucket[VERDICT_PASS] += 1
            bucket["decided"] += 1
        elif verdict == VERDICT_FAIL:
            bucket[VERDICT_FAIL] += 1
            bucket["decided"] += 1
        elif verdict == VERDICT_PENDING:
            bucket[VERDICT_PENDING] += 1

    result: dict[str, dict] = {}
    for code, bucket in buckets.items():
        decided = bucket["decided"]
        rate = (bucket[VERDICT_PASS] / decided) if decided else 0.0
        result[code] = {
            VERDICT_PASS: bucket[VERDICT_PASS],
            VERDICT_FAIL: bucket[VERDICT_FAIL],
            VERDICT_PENDING: bucket[VERDICT_PENDING],
            VERDICT_EXEMPT: bucket[VERDICT_EXEMPT],
            "decided": decided,
            "rate": round(rate, 4),
        }
    return result