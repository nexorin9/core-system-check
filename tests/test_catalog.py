"""条款目录（任务 5 · M-A）的加载与回指校验测试。

守五条底线：

1. **规模与结构**：条款数 ≥13（实际 14）、条款码唯一、形态可机读；
2. **依据可回指**：每条 basis_clause 在依据原文里、clause_text 出现在该条款正文里
   （BasisIndex 式比对，不许人肉保证）；且与金标准用例对同一条款的取值一致；
3. **缺依据即报错**：缺 basis_doc / basis_no / basis_clause / clause_text 加载即失败；
4. **fixability 三态齐全**：auto / manual / exempt 定义完整，每条取值合法；
5. **算子与阈值按契约校验**：算子越界被拒、threshold 类型错配被拒；白名单由契约派生。
"""

from __future__ import annotations

import json
import pathlib

import pytest
import yaml

from core_system_check.clauses import binding as binding_mod
from core_system_check.clauses.catalog import (
    FIXABILITY_STATES,
    SUPPORTED_OPERATORS,
    Clause,
    load_catalog,
    verify_basis_references,
)
from core_system_check.errors import IngestError
from core_system_check.gold.schema import load_basis_index, load_gold_cases

ROOT = pathlib.Path(__file__).resolve().parent.parent
GOLD_DIR = ROOT / "tests" / "gold"

#: needs 词表（与能力探测代理共同遵守）。
NEEDS_VOCAB = {
    "duty_roster",
    "is_workday",
    "staff_level",
    "minute_precision",
    "operation_event",
    "semantic_channel",
}


@pytest.fixture(scope="module")
def catalog():
    return load_catalog()


@pytest.fixture(scope="module")
def basis_index():
    return load_basis_index()


def _write_catalog(tmp_path, clauses, rule_set="v1"):
    payload = {"rule_set": rule_set, "clauses": clauses}
    path = tmp_path / "catalog.yaml"
    path.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _minimal_clause(**overrides):
    clause = {
        "clause_code": "CS-R01",
        "basis_doc": "domain/corpus/records/core_systems_18_医疗质量安全核心制度要点18项全文.html",
        "basis_no": "国卫医发〔2018〕8号",
        "basis_clause": "二、三级查房制度（二）4",
        "clause_text": "工作日每天至少查房2次",
        "operator": "daily_frequency",
        "threshold": 2,
        "workday": True,
        "fixability": "manual",
        "needs": ["duty_roster", "is_workday"],
    }
    clause.update(overrides)
    return clause


# ---------------------------------------------------------------------------
# 1. 规模与结构
# ---------------------------------------------------------------------------


def test_catalog_has_at_least_13_clauses(catalog):
    assert len(catalog.clauses) >= 13, f"条款数 {len(catalog.clauses)} 少于 13"
    # 实际落地 14 条：CS-R01–CS-R13 确定性 + CS-R14 语义
    assert len(catalog.clauses) == 14


def test_clause_codes_unique_and_wellformed(catalog):
    codes = catalog.codes
    assert len(codes) == len(set(codes)), "条款码重复"
    for code in codes:
        assert code.startswith("CS-R"), f"条款码 {code} 形态非法（应以 CS-R 开头）"


def test_every_clause_has_nonempty_basis_and_text(catalog):
    for clause in catalog.clauses:
        assert clause.basis_doc.strip(), f"{clause.clause_code} 缺 basis_doc"
        assert clause.basis_no.strip(), f"{clause.clause_code} 缺 basis_no"
        assert clause.basis_clause.strip(), f"{clause.clause_code} 缺 basis_clause"
        assert clause.clause_text.strip(), f"{clause.clause_code} 缺 clause_text"


# ---------------------------------------------------------------------------
# 2. 依据可回指（BasisIndex 式比对）
# ---------------------------------------------------------------------------


def test_basis_back_references_source_text(catalog, basis_index):
    """每条 basis_clause 在依据原文里，clause_text 出现在该条款正文里。"""
    problems = verify_basis_references(catalog, basis_index=basis_index)
    assert problems == [], f"依据回指失败：{[(p.clause_code, p.problem) for p in problems]}"


def test_basis_clause_exists_and_text_is_substring(catalog, basis_index):
    for clause in catalog.clauses:
        assert basis_index.has(clause.basis_clause), (
            f"{clause.clause_code} 的依据条款号「{clause.basis_clause}」在依据原文中查不到"
        )
        body = basis_index.text_of(clause.basis_clause)
        assert body, f"{clause.clause_code} 的依据条款正文为空"
        assert clause.clause_text.strip() in body, (
            f"{clause.clause_code} 的 clause_text 未出现在「{clause.basis_clause}」正文中"
        )


def test_catalog_basis_matches_gold_cases(catalog):
    """目录每条 basis 字段与金标准用例对同一条款的取值一致。

    CS-R14 语义条款在金标准里按记录类型回指不同制度定义（三级查房 / 会诊），
    目录取其一即可 —— 断言目录取值落在金标准该条款的取值集合之内。
    """
    cases = load_gold_cases(GOLD_DIR, basis_index=load_basis_index())
    gold_by_clause: dict[str, set[tuple[str, str, str]]] = {}
    for case in cases:
        basis = case.expected_basis
        gold_by_clause.setdefault(case.clause_code, set()).add(
            (basis["basis_doc"], basis["basis_no"], basis["basis_clause"])
        )
    for clause in catalog.clauses:
        triple = (clause.basis_doc, clause.basis_no, clause.basis_clause)
        if clause.clause_code in gold_by_clause:
            assert triple in gold_by_clause[clause.clause_code], (
                f"{clause.clause_code} 目录依据 {triple} 与金标准取值 "
                f"{gold_by_clause[clause.clause_code]} 不一致"
            )
        else:
            # 金标准未覆盖的条款也要能回指依据原文（不能是编造的条款号）
            assert load_basis_index().has(clause.basis_clause)


def test_needs_within_vocabulary(catalog):
    for clause in catalog.clauses:
        unknown = set(clause.needs) - NEEDS_VOCAB
        assert not unknown, f"{clause.clause_code} 的 needs 含词表外项：{unknown}"


# ---------------------------------------------------------------------------
# 3. 缺依据即报错
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing_field", ["basis_doc", "basis_no", "basis_clause", "clause_text"])
def test_missing_basis_field_rejected(tmp_path, missing_field):
    clause = _minimal_clause()
    clause.pop(missing_field)
    path = _write_catalog(tmp_path, [clause])
    with pytest.raises(IngestError) as excinfo:
        load_catalog(path)
    assert missing_field in str(excinfo.value) or "CS-R01" in str(excinfo.value)


def test_missing_basis_doc_error_code(tmp_path):
    clause = _minimal_clause()
    clause["basis_doc"] = ""
    path = _write_catalog(tmp_path, [clause])
    with pytest.raises(IngestError) as excinfo:
        load_catalog(path)
    assert excinfo.value.code == "E_UNKNOWN_COLUMN"


def test_duplicate_clause_code_rejected(tmp_path):
    path = _write_catalog(tmp_path, [_minimal_clause(), _minimal_clause()])
    with pytest.raises(IngestError):
        load_catalog(path)


# ---------------------------------------------------------------------------
# 4. fixability 三态齐全
# ---------------------------------------------------------------------------


def test_fixability_states_complete():
    assert FIXABILITY_STATES == ("auto", "manual", "exempt")


def test_every_clause_fixability_is_valid_state(catalog):
    for clause in catalog.clauses:
        assert clause.fixability in FIXABILITY_STATES, (
            f"{clause.clause_code} 的 fixability「{clause.fixability}」不在三态之内"
        )


def test_catalog_exercises_auto_and_manual(catalog):
    """目录实际用到 auto 与 manual 两态（exempt 是批次级动作，见 selectors，条款默认态不用）。"""
    states = {clause.fixability for clause in catalog.clauses}
    assert "auto" in states, "目录应至少有一条 fixability=auto（缺要素 / 缺签名类可提示补录）"
    assert "manual" in states, "目录应至少有一条 fixability=manual（查房记录类人工核实）"


# ---------------------------------------------------------------------------
# 5. 算子与阈值按契约校验
# ---------------------------------------------------------------------------


def test_supported_operators_derived_from_contract():
    """catalog 的算子白名单由 binding 契约派生（单一真源）。"""
    assert SUPPORTED_OPERATORS == binding_mod.SUPPORTED_OPERATORS
    assert SUPPORTED_OPERATORS == tuple(binding_mod.OPERATOR_CONTRACT.keys())


def test_operator_out_of_whitelist_rejected(tmp_path):
    clause = _minimal_clause(operator="nonexistent_operator")
    path = _write_catalog(tmp_path, [clause])
    with pytest.raises(IngestError) as excinfo:
        load_catalog(path)
    assert excinfo.value.code == "E_OPERATOR_UNREGISTERED"
    assert "nonexistent_operator" in str(excinfo.value)


def test_threshold_type_mismatch_rejected_for_frequency(tmp_path):
    """给频次算子传 dict（时限形态）→ 类型错配被拒。"""
    clause = _minimal_clause(operator="daily_frequency", threshold={"amount": 24, "unit": "hour"})
    path = _write_catalog(tmp_path, [clause])
    with pytest.raises(IngestError) as excinfo:
        load_catalog(path)
    assert excinfo.value.code == "E_THRESHOLD_TYPE_MISMATCH"


def test_threshold_type_mismatch_rejected_for_deadline(tmp_path):
    """给时限算子传裸整数 → 类型错配被拒。"""
    clause = _minimal_clause(
        clause_code="CS-R05",
        basis_clause="二、三级查房制度（二）4",
        clause_text="术者必须亲自在术前和术后24小时内查房",
        operator="deadline",
        threshold=24,  # 应为 {amount, unit}
        workday=None,
        deadline_id="postop_round",
    )
    path = _write_catalog(tmp_path, [clause])
    with pytest.raises(IngestError) as excinfo:
        load_catalog(path)
    assert excinfo.value.code == "E_THRESHOLD_TYPE_MISMATCH"


def test_missing_required_param_rejected(tmp_path):
    """频次算子缺 workday 关键参数 → 被拒。"""
    clause = _minimal_clause(operator="daily_frequency", threshold=2, workday=None)
    path = _write_catalog(tmp_path, [clause])
    with pytest.raises(IngestError) as excinfo:
        load_catalog(path)
    assert excinfo.value.code == "E_PARAM_MISSING"


def test_valid_full_catalog_loads(catalog):
    """真实目录装载成功，且每条算子都在契约之内、阈值类型匹配。"""
    for clause in catalog.clauses:
        contract = binding_mod.OPERATOR_CONTRACT[clause.operator]
        assert contract.threshold_check(clause.threshold), (
            f"{clause.clause_code} 阈值类型与算子契约不符"
        )