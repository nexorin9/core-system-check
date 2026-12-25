"""条款目录与判定算子绑定完整性自检（任务 21 · M-A）测试。

三类错配各能被检出且带条款码与算子名（用构造的坏目录）：

① 目录引用了契约未声明的算子 → 错误（E_OPERATOR_UNDECLARED）；
② 契约里有目录从未引用的算子 → 警告（孤儿算子）；
③ threshold 类型与算子期望不符 → 错误（E_THRESHOLD_TYPE_MISMATCH）。

正确目录自检通过且无孤儿算子；``cli doctor`` 能复现自检结论。
"""

from __future__ import annotations

import pathlib

import pytest
import yaml

from core_system_check.clauses.binding import (
    OPERATOR_CONTRACT,
    SUPPORTED_OPERATORS,
    validate_binding,
    validate_binding_or_raise,
)
from core_system_check.clauses.catalog import Catalog, Clause, load_catalog
from core_system_check.cli import main
from core_system_check.errors import IngestError


def _clause(operator="daily_frequency", threshold=2, clause_code="CS-R01", **params):
    return Clause(
        clause_code=clause_code,
        basis_doc="domain/corpus/records/core_systems_18_医疗质量安全核心制度要点18项全文.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        clause_text="工作日每天至少查房2次",
        operator=operator,
        threshold=threshold,
        workday=params.get("workday", True),
        fixability=params.get("fixability", "manual"),
        needs=params.get("needs", ()),
        level=params.get("level"),
        deadline_id=params.get("deadline_id"),
        min_title=params.get("min_title"),
        check_id=params.get("check_id"),
    )


def _catalog(clauses):
    return Catalog(rule_set="v1", clauses=tuple(clauses))


# ---------------------------------------------------------------------------
# 正确目录：自检通过且无孤儿算子
# ---------------------------------------------------------------------------


def test_correct_catalog_passes_binding():
    catalog = load_catalog()
    report = validate_binding(catalog)
    assert report.ok, f"正确目录自检应通过，实际错误：{[i.message for i in report.errors]}"
    assert report.errors == []


def test_correct_catalog_has_no_orphan_operators():
    """真实目录引用了契约全部 7 种算子 → 无孤儿算子。"""
    catalog = load_catalog()
    report = validate_binding(catalog)
    referenced = {clause.operator for clause in catalog.clauses}
    assert referenced == set(SUPPORTED_OPERATORS), "目录应覆盖契约全部算子（无孤儿）"
    assert report.orphans() == []
    #  validate_binding_or_raise 对正确目录不抛
    validate_binding_or_raise(catalog)


def test_contract_covers_expected_operators_and_clauses():
    """契约数据化齐全：7 种算子，条款码集合与目录一致。"""
    assert set(OPERATOR_CONTRACT.keys()) == {
        "daily_frequency",
        "weekly_level_frequency",
        "deadline",
        "participant_count",
        "element_completeness",
        "existence_check",
        "semantic",
    }
    catalog = load_catalog()
    for operator, contract in OPERATOR_CONTRACT.items():
        clause_codes = {c.clause_code for c in catalog.by_operator(operator)}
        assert clause_codes <= set(contract.clauses), (
            f"算子 {operator} 的条款 {clause_codes} 超出契约声明 {contract.clauses}"
        )


# ---------------------------------------------------------------------------
# ① 未声明算子 → 错误（带条款码与算子名）
# ---------------------------------------------------------------------------


def test_undeclared_operator_detected():
    catalog = _catalog([_clause(operator="nonexistent_op", clause_code="CS-R01")])
    report = validate_binding(catalog)
    assert not report.ok
    errors = [i for i in report.errors if i.code == "E_OPERATOR_UNDECLARED"]
    assert len(errors) == 1
    assert errors[0].clause_code == "CS-R01"
    assert errors[0].operator == "nonexistent_op"
    assert "CS-R01" in errors[0].message
    assert "nonexistent_op" in errors[0].message


def test_undeclared_operator_raises_via_or_raise():
    catalog = _catalog([_clause(operator="ghost", clause_code="CS-R77")])
    with pytest.raises(IngestError) as excinfo:
        validate_binding_or_raise(catalog)
    assert "CS-R77" in str(excinfo.value)


# ---------------------------------------------------------------------------
# ③ threshold 类型错配 → 错误（带条款码与算子名）
# ---------------------------------------------------------------------------


def test_threshold_type_mismatch_detected_for_deadline():
    """时限算子收到裸整数 → 错配。"""
    catalog = _catalog(
        [_clause(operator="deadline", threshold=24, clause_code="CS-R05", deadline_id="postop_round")]
    )
    report = validate_binding(catalog)
    assert not report.ok
    errors = [i for i in report.errors if i.code == "E_THRESHOLD_TYPE_MISMATCH"]
    assert len(errors) == 1
    assert errors[0].clause_code == "CS-R05"
    assert errors[0].operator == "deadline"
    assert "CS-R05" in errors[0].message
    assert "deadline" in errors[0].message


def test_threshold_type_mismatch_detected_for_frequency():
    """频次算子收到 dict（时限形态）→ 错配。"""
    catalog = _catalog([_clause(operator="daily_frequency", threshold={"amount": 10, "unit": "minute"})])
    report = validate_binding(catalog)
    assert not report.ok
    assert any(i.code == "E_THRESHOLD_TYPE_MISMATCH" for i in report.errors)


def test_threshold_type_mismatch_detected_for_element_completeness():
    """要素算子收到字符串（应为 list[str]）→ 错配。"""
    catalog = _catalog([_clause(operator="element_completeness", threshold="人员", clause_code="CS-R12")])
    report = validate_binding(catalog)
    assert not report.ok
    assert any(i.code == "E_THRESHOLD_TYPE_MISMATCH" and i.clause_code == "CS-R12" for i in report.errors)


# ---------------------------------------------------------------------------
# ② 孤儿算子 → 警告（不阻断，但可见）
# ---------------------------------------------------------------------------


def test_orphan_operators_warned():
    """目录只引用 daily_frequency → 其余 6 种算子为孤儿（警告，不报错）。"""
    catalog = _catalog([_clause(operator="daily_frequency")])
    report = validate_binding(catalog)
    assert report.ok, "孤儿算子只是警告，不应阻断"
    orphans = report.orphans()
    assert len(orphans) == len(SUPPORTED_OPERATORS) - 1
    orphan_names = {i.operator for i in orphans}
    assert orphan_names == set(SUPPORTED_OPERATORS) - {"daily_frequency"}
    assert all(i.kind == "warning" for i in orphans)


# ---------------------------------------------------------------------------
# 加载器层：坏目录在 load_catalog 即被拒（自检接进启动路径）
# ---------------------------------------------------------------------------


def _write_bad_catalog(tmp_path, clause):
    path = tmp_path / "bad_catalog.yaml"
    path.write_text(
        yaml.safe_dump({"rule_set": "v1", "clauses": [clause]}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def _base_clause(**overrides):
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


def test_load_catalog_rejects_undeclared_operator(tmp_path):
    path = _write_bad_catalog(tmp_path, _base_clause(operator="nonexistent_op"))
    with pytest.raises(IngestError) as excinfo:
        load_catalog(path)
    assert excinfo.value.code in ("E_OPERATOR_UNREGISTERED", "E_OPERATOR_UNDECLARED")


def test_load_catalog_rejects_threshold_mismatch(tmp_path):
    path = _write_bad_catalog(
        tmp_path,
        _base_clause(
            clause_code="CS-R05",
            basis_clause="二、三级查房制度（二）4",
            clause_text="术者必须亲自在术前和术后24小时内查房",
            operator="deadline",
            threshold=24,
            workday=None,
            deadline_id="postop_round",
        ),
    )
    with pytest.raises(IngestError) as excinfo:
        load_catalog(path)
    assert excinfo.value.code == "E_THRESHOLD_TYPE_MISMATCH"


# ---------------------------------------------------------------------------
# CLI doctor 复现自检结论
# ---------------------------------------------------------------------------


def test_doctor_reproduces_binding_conclusion(capsys):
    code = main(["doctor"])
    out = capsys.readouterr().out
    assert code == 0
    assert "绑定自检结论" in out
    assert "通过" in out
    assert "条款数：14" in out
    assert "孤儿算子：无" in out
    assert "已实现算子：daily_frequency" in out
    # 凭据位只报存在与否，不打印值
    assert "EMR_API_TOKEN" in out
    assert "凭据位配置" in out


def test_doctor_bad_catalog_returns_nonzero(tmp_path, capsys):
    path = _write_bad_catalog(tmp_path, _base_clause(operator="nonexistent_op"))
    code = main(["doctor", "--catalog", str(path)])
    err = capsys.readouterr().err
    assert code == 2, "自检错误时 doctor 退出码必须非 0"
    assert "E_OPERATOR_UNREGISTERED" in err or "E_OPERATOR_UNDECLARED" in err