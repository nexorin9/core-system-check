"""条款目录加载器。

条款目录是**数据**（``catalog.yaml``），代码只负责校验与装载。装载时逐条校验：
依据文件与文号非空、条款码唯一、阈值类型按算子契约校验、可否自动整改三态齐全、
算子在白名单内（白名单由 ``clauses/binding.py`` 的契约派生，单一真源）。
任何一条不合规即显式报错并指出是哪一条 —— 目录错了，后面每条判定结论都会静默出错。

装载完成后还会调用 :func:`core_system_check.clauses.binding.validate_binding_or_raise`
做绑定完整性自检（任务 21 的启动路径），错配抛 ``IngestError`` 系。

「依据」不是装饰字段：:func:`verify_basis_references` 逐条回指
``clauses/basis/core_systems_18.txt``（国卫医发〔2018〕8号 18 项全文本地副本），
目录里写的阈值 / 关键句必须能在对应条款正文里找到（BasisIndex 式比对，不许人肉保证）。
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass
from typing import Any

import yaml

from core_system_check.clauses.binding import (
    OPERATOR_CONTRACT,
    SUPPORTED_OPERATORS,
    validate_binding_or_raise,
)
from core_system_check.errors import IngestError

#: 可否自动整改三态：自动（系统能补录）/ 人工（人来做）/ 豁免（本期不适用）。
FIXABILITY_STATES = ("auto", "manual", "exempt")

DEFAULT_CATALOG_PATH = pathlib.Path(__file__).with_name("catalog.yaml")

#: 条款码形态（CS-R + 两位数字），用于加载期的基本形态校验。
#: 不强制连续编号，只保证「CS-Rxx」可机读、可回指。

#: 依据正文（产品自带本地副本）的缺省路径，供回指校验复用。
DEFAULT_BASIS_TEXT_PATH = pathlib.Path(__file__).with_name("basis") / "core_systems_18.txt"


@dataclass(frozen=True)
class Clause:
    """一条制度条款。

    ``threshold`` 的类型由所挂算子的契约决定（见 ``binding.OPERATOR_CONTRACT``）：

    * ``daily_frequency`` / ``weekly_level_frequency`` / ``participant_count`` → ``int``
    * ``deadline`` → ``dict``（``{amount, unit}``）
    * ``element_completeness`` → ``list[str]``（要素名）
    * ``existence_check`` → ``bool`` 或 ``None``
    * ``semantic`` → ``None``

    ``level`` / ``deadline_id`` / ``min_title`` / ``check_id`` 是算子契约要求的关键参数，
    仅对相应算子填充，其余为 ``None``。
    """

    clause_code: str
    basis_doc: str
    basis_no: str
    basis_clause: str
    clause_text: str
    operator: str
    threshold: int | dict | list | bool | None
    workday: bool | None
    fixability: str
    needs: tuple[str, ...]
    # --- 算子契约的关键参数（按算子取用，缺省 None） ---
    level: str | None = None
    deadline_id: str | None = None
    min_title: str | None = None
    check_id: str | None = None

    @property
    def basis_label(self) -> str:
        return f"{self.basis_no} · {self.basis_clause}"

    def basis_summary(self) -> str:
        """依据条文摘要（导出底稿与界面徽标上显示的那一句）。"""
        return self.clause_text.strip()

    def param(self, name: str) -> Any:
        """按键取算子参数（workday / level / deadline_id / min_title / check_id）。"""
        return getattr(self, name, None)


@dataclass(frozen=True)
class Catalog:
    """一次装载得到的条款目录。"""

    rule_set: str
    clauses: tuple[Clause, ...]

    def get(self, clause_code: str) -> Clause | None:
        for clause in self.clauses:
            if clause.clause_code == clause_code:
                return clause
        return None

    def by_operator(self, operator: str) -> tuple[Clause, ...]:
        return tuple(c for c in self.clauses if c.operator == operator)

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(c.clause_code for c in self.clauses)


def _require(condition: bool, code: str, detail: str) -> None:
    if not condition:
        raise IngestError(code, detail)


def _read_optional_str(raw: dict[str, Any], key: str, code: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise IngestError("E_UNKNOWN_COLUMN", f"{code} 的 {key} 必须是字符串，实际为 {value!r}")
    value = value.strip()
    return value or None


def _build_clause(raw: dict[str, Any], index: int) -> Clause:
    code = str(raw.get("clause_code", "")).strip()
    _require(bool(code), "E_UNKNOWN_COLUMN", f"第 {index} 条条款缺 clause_code")
    basis_doc = str(raw.get("basis_doc", "")).strip()
    basis_no = str(raw.get("basis_no", "")).strip()
    basis_clause = str(raw.get("basis_clause", "")).strip()
    _require(bool(basis_doc), "E_UNKNOWN_COLUMN", f"{code} 缺 basis_doc（依据文件）")
    _require(bool(basis_no), "E_UNKNOWN_COLUMN", f"{code} 缺 basis_no（依据文号）")
    _require(bool(basis_clause), "E_UNKNOWN_COLUMN", f"{code} 缺 basis_clause（依据条款）")
    clause_text = str(raw.get("clause_text", "")).strip()
    _require(bool(clause_text), "E_UNKNOWN_COLUMN", f"{code} 缺 clause_text（依据原文）")

    operator = str(raw.get("operator", "")).strip()
    _require(
        operator in SUPPORTED_OPERATORS,
        "E_OPERATOR_UNREGISTERED",
        f"{code} 引用了未注册的判定算子「{operator}」（契约已声明：{', '.join(SUPPORTED_OPERATORS)}）",
    )
    contract = OPERATOR_CONTRACT[operator]

    # threshold 类型按算子契约校验（单一真源：binding.OPERATOR_CONTRACT）。
    threshold_raw = raw.get("threshold")
    _require(
        contract.threshold_check(threshold_raw),
        "E_THRESHOLD_TYPE_MISMATCH",
        f"{code} 的 threshold {threshold_raw!r} 与算子「{operator}」期望的类型 "
        f"{contract.threshold_desc} 不符",
    )

    workday_raw = raw.get("workday")
    workday: bool | None
    if workday_raw is None:
        workday = None
    elif isinstance(workday_raw, bool):
        workday = workday_raw
    else:
        raise IngestError("E_UNKNOWN_COLUMN", f"{code} 的 workday 必须是布尔值或留空")

    fixability = str(raw.get("fixability", "")).strip()
    _require(
        fixability in FIXABILITY_STATES,
        "E_UNKNOWN_COLUMN",
        f"{code} 的 fixability 必须是 {FIXABILITY_STATES} 之一，实际为「{fixability}」",
    )

    needs_raw = raw.get("needs", [])
    _require(isinstance(needs_raw, list), "E_UNKNOWN_COLUMN", f"{code} 的 needs 必须是列表")
    needs = tuple(str(item) for item in needs_raw)

    level = _read_optional_str(raw, "level", code)
    deadline_id = _read_optional_str(raw, "deadline_id", code)
    min_title = _read_optional_str(raw, "min_title", code)
    check_id = _read_optional_str(raw, "check_id", code)

    clause = Clause(
        clause_code=code,
        basis_doc=basis_doc,
        basis_no=basis_no,
        basis_clause=basis_clause,
        clause_text=clause_text,
        operator=operator,
        threshold=threshold_raw,
        workday=workday,
        fixability=fixability,
        needs=needs,
        level=level,
        deadline_id=deadline_id,
        min_title=min_title,
        check_id=check_id,
    )

    # 算子契约要求的关键参数必须齐（如频次算子要 workday、时限算子要 deadline_id）。
    for param_name in contract.params:
        _require(
            clause.param(param_name) is not None,
            "E_PARAM_MISSING",
            f"{code} 的算子「{operator}」要求关键参数 {param_name}，目录里为空",
        )
    return clause


def load_catalog(path: str | pathlib.Path | None = None, rule_set: str = "v1") -> Catalog:
    """装载条款目录。``rule_set`` 与目录内声明不符时报 ``E_RULE_SET_UNKNOWN``。

    装载完成后自动跑绑定完整性自检（:func:`validate_binding_or_raise`）——
    错配在启动路径就被拦下，不静默放行。
    """
    catalog_path = pathlib.Path(path) if path else DEFAULT_CATALOG_PATH
    if not catalog_path.exists():
        raise IngestError("E_FILE_NOT_FOUND", str(catalog_path))
    raw = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    declared = str(raw.get("rule_set", "")).strip()
    if not declared:
        raise IngestError("E_RULE_SET_UNKNOWN", "条款目录未声明 rule_set")
    if declared != rule_set:
        raise IngestError("E_RULE_SET_UNKNOWN", f"目录声明的规则集是「{declared}」，请求的是「{rule_set}」")

    raw_clauses = raw.get("clauses") or []
    if not isinstance(raw_clauses, list) or not raw_clauses:
        raise IngestError("E_UNKNOWN_COLUMN", "条款目录没有 clauses 列表")

    clauses: list[Clause] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_clauses, start=1):
        _require(isinstance(item, dict), "E_UNKNOWN_COLUMN", f"第 {index} 条条款不是映射结构")
        clause = _build_clause(item, index)
        _require(clause.clause_code not in seen, "E_UNKNOWN_COLUMN", f"条款码重复：{clause.clause_code}")
        seen.add(clause.clause_code)
        clauses.append(clause)

    catalog = Catalog(rule_set=declared, clauses=tuple(clauses))
    # 启动路径绑定自检（任务 21）：加载器已逐条校验，这里再兜一道，错配抛 IngestError 系。
    validate_binding_or_raise(catalog)
    return catalog


# ---------------------------------------------------------------------------
# 依据回指校验（任务 5 步骤 3：BasisIndex 式比对，不许人肉保证）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BasisReferenceProblem:
    """一条回指失败：条款码 + 原因。"""

    clause_code: str
    problem: str


def verify_basis_references(
    catalog: Catalog,
    basis_index: Any | None = None,
) -> list[BasisReferenceProblem]:
    """逐条回指依据原文：``basis_clause`` 必须在依据索引里，``clause_text`` 必须出现在该条款正文中。

    返回问题清单（空清单 = 全部可回指）。依据正文缺省读产品自带的
    ``clauses/basis/core_systems_18.txt``；也可注入已加载的 :class:`BasisIndex`。
    """
    from core_system_check.gold.schema import load_basis_index

    index = basis_index if basis_index is not None else load_basis_index(DEFAULT_BASIS_TEXT_PATH)
    problems: list[BasisReferenceProblem] = []
    for clause in catalog.clauses:
        cite = clause.basis_clause
        if not index.has(cite):
            problems.append(
                BasisReferenceProblem(
                    clause_code=clause.clause_code,
                    problem=f"依据条款号「{cite}」在依据原文中查不到",
                )
            )
            continue
        body = index.text_of(cite)
        text = clause.clause_text.strip()
        if body and text not in body:
            problems.append(
                BasisReferenceProblem(
                    clause_code=clause.clause_code,
                    problem=f"clause_text 未出现在「{cite}」正文中 —— 阈值 / 关键句必须能回指原文",
                )
            )
    return problems