"""条款目录与判定算子的绑定契约与完整性自检（任务 21 · M-A）。

条款目录写「按 (病区, 医师, 日) 聚合查房次数且 ≥2」，判定内核提供「频次算子」，
两者靠本模块的 :data:`OPERATOR_CONTRACT` 连起来。这张契约表是**单一真源**：

* 每种算子声明：阈值类型契约、所需关键参数、适用条款码集合；
* ``clauses/catalog.py`` 的 ``SUPPORTED_OPERATORS`` 白名单由契约派生（不再各写一份）；
* :func:`validate_binding` 自检三类错配，程序启动路径（``load_catalog`` 之后）与
  ``cli doctor`` 都会调用，错配立即报出来，不等到月底看报表才发现。

三类错配（与任务 21 步骤 2 对齐）：

① 目录引用了契约未声明的算子 → **错误**（带条款码与算子名）；
② 契约里有目录从未引用的算子 → **警告**（孤儿算子，列出算子名）；
③ threshold 类型与算子期望不符（如给频次算子传时间戳 / dict）→ **错误**（带条款码与算子名）。

附加一致性检查（警告级，不误伤）：条款所挂算子不在该算子声明的适用条款码集合内。

错误码经 :func:`core_system_check.errors.register_error_codes` 在本模块登记，
**不直接改** ``errors.py`` 的 ``ERROR_CODES`` 基础表（那张表由另一代理负责扩展）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from core_system_check.errors import ErrorCode, register_error_codes

if TYPE_CHECKING:  # 仅类型提示，避免运行时循环导入
    from core_system_check.clauses.catalog import Catalog


# ---------------------------------------------------------------------------
# 本模块登记的扩展错误码
# ---------------------------------------------------------------------------

def _c(code: str, meaning: str, action: str) -> ErrorCode:
    return ErrorCode(code=code, meaning=meaning, action=action)


BINDING_ERROR_CODES = (
    _c(
        "E_OPERATOR_UNDECLARED",
        "条款目录引用了绑定契约未声明的判定算子",
        "在 clauses/binding.py 的 OPERATOR_CONTRACT 中补声明该算子，或改正条款目录的 operator 字段；二者必须同源",
    ),
    _c(
        "E_THRESHOLD_TYPE_MISMATCH",
        "条款 threshold 的类型与所挂算子的期望不符",
        "按算子契约核对 threshold 类型（频次=整数 / 时限={amount,unit} / 要素=字符串列表 / 存在性=布尔或留空）后改正目录",
    ),
    _c(
        "E_PARAM_MISSING",
        "条款缺少所挂算子要求的关键参数",
        "按算子契约补齐参数（如 workday / level / deadline_id / min_title / check_id）后重跑",
    ),
)

register_error_codes(BINDING_ERROR_CODES)


# ---------------------------------------------------------------------------
# threshold 类型判定（与算子契约一一对应）
# ---------------------------------------------------------------------------

def _is_int(value: Any) -> bool:
    """整数（不含布尔 —— True/False 不是次数）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_int_threshold(value: Any) -> bool:
    """频次 / 人数类算子的阈值：非负整数。"""
    return _is_int(value) and value >= 0


def _is_deadline_threshold(value: Any) -> bool:
    """时限类算子的阈值：``{amount: 正整数, unit: minute|hour|day}``。"""
    if not isinstance(value, dict):
        return False
    if not _is_int(value.get("amount")) or value.get("amount", 0) <= 0:
        return False
    return value.get("unit") in ("minute", "hour", "day")


def _is_str_list_threshold(value: Any) -> bool:
    """要素完整性类算子的阈值：字符串列表（要素名）。"""
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_bool_or_none_threshold(value: Any) -> bool:
    """存在性类算子的阈值：布尔或留空。"""
    return value is None or isinstance(value, bool)


def _is_none_threshold(value: Any) -> bool:
    """语义类算子：无阈值。"""
    return value is None


# ---------------------------------------------------------------------------
# 绑定契约（单一真源）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OperatorContract:
    """一种判定算子的契约声明。

    ``threshold_desc`` 是给人看的阈值类型说明；``threshold_check`` 是程序用的类型判定；
    ``params`` 是条款必须提供的关键参数名（空元组表示无额外参数）；
    ``clauses`` 是该算子适用的条款码集合（用于附加一致性检查与 doctor 摘要）。
    """

    name: str
    threshold_desc: str
    threshold_check: Callable[[Any], bool]
    params: tuple[str, ...]
    clauses: tuple[str, ...]


# 与任务 5 的算子契约表逐行对齐（名字与阈值类型以此为准）。
OPERATOR_CONTRACT: dict[str, OperatorContract] = {
    "daily_frequency": OperatorContract(
        name="daily_frequency",
        threshold_desc="int（次数）",
        threshold_check=_is_int_threshold,
        params=("workday",),
        clauses=("CS-R01", "CS-R02"),
    ),
    "weekly_level_frequency": OperatorContract(
        name="weekly_level_frequency",
        threshold_desc="int（次数）",
        threshold_check=_is_int_threshold,
        params=("level",),
        clauses=("CS-R03", "CS-R04"),
    ),
    "deadline": OperatorContract(
        name="deadline",
        threshold_desc="{amount:int, unit:minute|hour|day}",
        threshold_check=_is_deadline_threshold,
        params=("deadline_id",),
        clauses=("CS-R05", "CS-R06", "CS-R07", "CS-R09"),
    ),
    "participant_count": OperatorContract(
        name="participant_count",
        threshold_desc="int（人数）",
        threshold_check=_is_int_threshold,
        params=("min_title",),
        clauses=("CS-R08",),
    ),
    # element_completeness 的「要素列表」即 threshold 本身（list[str]），无额外参数位。
    "element_completeness": OperatorContract(
        name="element_completeness",
        threshold_desc="list[str]（要素名）",
        threshold_check=_is_str_list_threshold,
        params=(),
        clauses=("CS-R12", "CS-R13"),
    ),
    "existence_check": OperatorContract(
        name="existence_check",
        threshold_desc="bool 或留空",
        threshold_check=_is_bool_or_none_threshold,
        params=("check_id",),
        clauses=("CS-R10", "CS-R11"),
    ),
    "semantic": OperatorContract(
        name="semantic",
        threshold_desc="无阈值",
        threshold_check=_is_none_threshold,
        params=(),
        clauses=("CS-R14",),
    ),
}

# 算子名白名单由契约派生 —— catalog.py 的 SUPPORTED_OPERATORS 亦源于此（单一真源）。
SUPPORTED_OPERATORS: tuple[str, ...] = tuple(OPERATOR_CONTRACT.keys())


# ---------------------------------------------------------------------------
# 自检结果
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BindingIssue:
    """一条自检发现：错误 / 警告 / 附加一致性提示。"""

    kind: str  # "error" | "warning" | "notice"
    code: str
    clause_code: str
    operator: str
    message: str


@dataclass
class BindingReport:
    """一次自检的完整结论。"""

    issues: list[BindingIssue] = field(default_factory=list)

    @property
    def errors(self) -> list[BindingIssue]:
        return [item for item in self.issues if item.kind == "error"]

    @property
    def warnings(self) -> list[BindingIssue]:
        return [item for item in self.issues if item.kind == "warning"]

    @property
    def notices(self) -> list[BindingIssue]:
        return [item for item in self.issues if item.kind == "notice"]

    @property
    def ok(self) -> bool:
        """无错误即通过（警告不阻断启动，但必须可见）。"""
        return not self.errors

    def orphans(self) -> list[BindingIssue]:
        """孤儿算子（契约里有、目录从未引用的算子）。"""
        return [item for item in self.issues if item.code == "E_ORPHAN_OPERATOR"]


# 孤儿算子只作警告，不占用错误码表；这里保留一个标识供 orphans() 过滤。
_ORPHAN_CODE = "E_ORPHAN_OPERATOR"


def validate_binding(catalog: "Catalog") -> BindingReport:
    """对条款目录做绑定完整性自检（三类错配 + 附加一致性）。

    返回 :class:`BindingReport`，**不抛异常** —— 由调用方（启动路径 / doctor / 测试）
    决定是报错还是仅展示。错误必须带条款码与算子名，不得静默跳过。
    """
    report = BindingReport()
    referenced: set[str] = set()

    for clause in catalog.clauses:
        code = clause.clause_code
        operator = clause.operator
        contract = OPERATOR_CONTRACT.get(operator)

        # ① 目录引用了契约未声明的算子 → 错误
        if contract is None:
            report.issues.append(
                BindingIssue(
                    kind="error",
                    code="E_OPERATOR_UNDECLARED",
                    clause_code=code,
                    operator=operator,
                    message=(
                        f"{code} 引用了绑定契约未声明的判定算子「{operator}」"
                        f"（契约已声明：{', '.join(SUPPORTED_OPERATORS)}）"
                    ),
                )
            )
            continue

        referenced.add(operator)

        # ③ threshold 类型与算子期望不符 → 错误（带条款码与算子名）
        if not contract.threshold_check(clause.threshold):
            report.issues.append(
                BindingIssue(
                    kind="error",
                    code="E_THRESHOLD_TYPE_MISMATCH",
                    clause_code=code,
                    operator=operator,
                    message=(
                        f"{code} 的 threshold {clause.threshold!r} 与算子「{operator}」期望的类型"
                        f" {contract.threshold_desc} 不符"
                    ),
                )
            )

        # 附加一致性（notice 级）：条款所挂算子不在其声明的适用条款码集合内
        if code not in contract.clauses:
            report.issues.append(
                BindingIssue(
                    kind="notice",
                    code="E_CLAUSE_OPERATOR_APPLICABILITY",
                    clause_code=code,
                    operator=operator,
                    message=(
                        f"{code} 挂在算子「{operator}」下，但契约声明该算子适用于 "
                        f"{', '.join(contract.clauses)}"
                    ),
                )
            )

    # ② 契约里有目录从未引用的算子 → 警告（孤儿算子）
    for operator in SUPPORTED_OPERATORS:
        if operator not in referenced:
            contract = OPERATOR_CONTRACT[operator]
            report.issues.append(
                BindingIssue(
                    kind="warning",
                    code=_ORPHAN_CODE,
                    clause_code="",
                    operator=operator,
                    message=(
                        f"算子「{operator}」在契约中声明（适用 {', '.join(contract.clauses)}），"
                        f"但条款目录从未引用 —— 孤儿算子"
                    ),
                )
            )

    return report


def validate_binding_or_raise(catalog: "Catalog") -> BindingReport:
    """自检并在有错误时抛 ``IngestError``（启动路径用）。

    多条错误合并进一条 ``IngestError``，detail 逐行列出条款码与算子名。
    """
    from core_system_check.errors import IngestError

    report = validate_binding(catalog)
    if not report.ok:
        lines = [f"[{item.code}] {item.message}" for item in report.errors]
        # 用第一条错误的码承载（meaning/action 仍可读），detail 逐行列全部错配。
        raise IngestError(report.errors[0].code, "；".join(lines))
    return report
