"""分层选择器（任务 20 · M-A）测试。

守五条：

1. 三层解析优先级正确（院级默认 → 科室覆盖 → 单批次豁免），且断言来源层；
2. 科室覆盖只在目标科室生效（其他科室仍用院级默认）；
3. 无理由 / 空白 /「其他」豁免被拒，错误码明确（E_EXEMPT_NO_REASON）；
4. 豁免条目在统计中单列且不计入达成率分子（分母只计已判定）；
5. 覆盖只能动口径字段，依据 / 身份字段被拒；豁免条款码必须在目录内。
"""

from __future__ import annotations

import pathlib

import pytest
import yaml

from core_system_check.clauses.catalog import load_catalog
from core_system_check.clauses.selectors import (
    LAYER_BATCH,
    LAYER_HOSPITAL,
    LAYER_WARD,
    ClauseSelector,
    Exemption,
    compliance_with_exemptions,
    format_exemptions,
    validate_exemptions,
)
from core_system_check.errors import IngestError

ROOT = pathlib.Path(__file__).resolve().parent.parent

VALID_REASON = "急诊手术按制度豁免术前讨论，本期不适用"


@pytest.fixture(scope="module")
def catalog():
    return load_catalog()


def _write_overrides(tmp_path, wards):
    path = tmp_path / "overrides.yaml"
    path.write_text(
        yaml.safe_dump({"overrides": wards}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# 1. 三层解析优先级与来源层
# ---------------------------------------------------------------------------


def test_hospital_default_layer(catalog):
    selector = ClauseSelector(catalog)
    resolved = selector.resolve("CS-R01")
    assert resolved.layer == LAYER_HOSPITAL
    assert resolved.clause.threshold == 2  # 院级默认阈值
    assert not resolved.is_exempt


def test_ward_override_takes_precedence_and_records_layer(catalog, tmp_path):
    path = _write_overrides(tmp_path, {"WARD01": {"CS-R01": {"threshold": 3}}})
    selector = ClauseSelector(catalog, overrides_path=path)
    resolved = selector.resolve("CS-R01", ward_code="WARD01")
    assert resolved.layer == LAYER_WARD
    assert resolved.clause.threshold == 3  # 科室覆盖生效
    assert "threshold" in resolved.overrides_applied


def test_batch_exemption_is_top_layer(catalog):
    selector = ClauseSelector(catalog, exemptions=[{"clause_code": "CS-R10", "reason": VALID_REASON}])
    resolved = selector.resolve("CS-R10", ward_code="WARD01")
    assert resolved.layer == LAYER_BATCH
    assert resolved.is_exempt
    assert resolved.exemption.reason == VALID_REASON


def test_ward_override_and_exemption_both_apply(catalog, tmp_path):
    """科室覆盖改字段 + 批次豁免定结论：豁免层最高，覆盖字段仍生效。"""
    path = _write_overrides(tmp_path, {"WARD01": {"CS-R01": {"threshold": 5}}})
    selector = ClauseSelector(
        catalog,
        overrides_path=path,
        exemptions=[{"clause_code": "CS-R01", "reason": VALID_REASON}],
    )
    resolved = selector.resolve("CS-R01", ward_code="WARD01")
    assert resolved.layer == LAYER_BATCH  # 豁免是最后一层
    assert resolved.clause.threshold == 5  # 科室覆盖仍套用于字段
    assert resolved.is_exempt


def test_resolve_all_covers_catalog(catalog):
    selector = ClauseSelector(catalog)
    resolved = selector.resolve_all(ward_code="WARD01")
    assert [r.clause_code for r in resolved] == list(catalog.codes)


# ---------------------------------------------------------------------------
# 2. 科室覆盖只在目标科室生效
# ---------------------------------------------------------------------------


def test_ward_override_only_affects_target_ward(catalog, tmp_path):
    path = _write_overrides(tmp_path, {"WARD01": {"CS-R01": {"threshold": 3}}})
    selector = ClauseSelector(catalog, overrides_path=path)
    # 目标科室 → 覆盖生效
    assert selector.resolve("CS-R01", ward_code="WARD01").clause.threshold == 3
    assert selector.resolve("CS-R01", ward_code="WARD01").layer == LAYER_WARD
    # 其他科室 → 仍用院级默认
    assert selector.resolve("CS-R01", ward_code="WARD02").clause.threshold == 2
    assert selector.resolve("CS-R01", ward_code="WARD02").layer == LAYER_HOSPITAL
    # 无科室 → 院级默认
    assert selector.resolve("CS-R01").clause.threshold == 2
    assert selector.resolve("CS-R01").layer == LAYER_HOSPITAL


def test_override_can_change_needs(catalog, tmp_path):
    path = _write_overrides(tmp_path, {"WARD01": {"CS-R01": {"needs": ["duty_roster"]}}})
    selector = ClauseSelector(catalog, overrides_path=path)
    resolved = selector.resolve("CS-R01", ward_code="WARD01")
    assert resolved.needs == ("duty_roster",)
    assert "needs" in resolved.overrides_applied


# ---------------------------------------------------------------------------
# 3. 豁免校验：无理由 / 空白 /「其他」被拒
# ---------------------------------------------------------------------------


def test_exemption_missing_reason_rejected(catalog):
    with pytest.raises(IngestError) as excinfo:
        ClauseSelector(catalog, exemptions=[{"clause_code": "CS-R01"}])
    assert excinfo.value.code == "E_EXEMPT_NO_REASON"


def test_exemption_blank_reason_rejected(catalog):
    for blank in ("", "   ", "\t"):
        with pytest.raises(IngestError) as excinfo:
            ClauseSelector(catalog, exemptions=[{"clause_code": "CS-R01", "reason": blank}])
        assert excinfo.value.code == "E_EXEMPT_NO_REASON"


@pytest.mark.parametrize("reason", ["其他", "同上", "无理由", "-", "n/a", "none", "未填写"])
def test_exemption_uninformative_reason_rejected(catalog, reason):
    with pytest.raises(IngestError) as excinfo:
        ClauseSelector(catalog, exemptions=[{"clause_code": "CS-R01", "reason": reason}])
    assert excinfo.value.code == "E_EXEMPT_NO_REASON"
    assert reason in str(excinfo.value) or "无信息量" in str(excinfo.value)


def test_exemption_valid_reason_accepted(catalog):
    exemptions = validate_exemptions([{"clause_code": "CS-R01", "reason": VALID_REASON}])
    assert exemptions == [Exemption(clause_code="CS-R01", reason=VALID_REASON)]


def test_exemption_malformed_entry_rejected(catalog):
    with pytest.raises(IngestError) as excinfo:
        ClauseSelector(catalog, exemptions=[{"reason": VALID_REASON}])  # 缺 clause_code
    assert excinfo.value.code == "E_EXEMPT_MALFORMED"


def test_exemption_unknown_clause_rejected(catalog):
    with pytest.raises(IngestError) as excinfo:
        ClauseSelector(catalog, exemptions=[{"clause_code": "CS-R99", "reason": VALID_REASON}])
    assert excinfo.value.code == "E_CLAUSE_NOT_IN_CATALOG"


def test_resolve_unknown_clause_rejected(catalog):
    selector = ClauseSelector(catalog)
    with pytest.raises(IngestError) as excinfo:
        selector.resolve("CS-R99")
    assert excinfo.value.code == "E_CLAUSE_NOT_IN_CATALOG"


# ---------------------------------------------------------------------------
# 4. 覆盖字段白名单（依据 / 身份字段不可覆盖）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["basis_doc", "basis_no", "basis_clause", "clause_text", "operator", "clause_code"])
def test_forbidden_override_field_rejected(catalog, tmp_path, field):
    path = _write_overrides(tmp_path, {"WARD01": {"CS-R01": {field: "x"}}})
    selector = ClauseSelector(catalog, overrides_path=path)
    with pytest.raises(IngestError) as excinfo:
        selector.resolve("CS-R01", ward_code="WARD01")
    assert excinfo.value.code == "E_OVERRIDE_FIELD_UNKNOWN"


# ---------------------------------------------------------------------------
# 5. 豁免单列：不计入达成率分子，分母只计已判定
# ---------------------------------------------------------------------------


def _rows():
    return [
        {"clause_code": "CS-R01", "verdict": "达标"},
        {"clause_code": "CS-R01", "verdict": "达标"},
        {"clause_code": "CS-R01", "verdict": "不达标"},
        {"clause_code": "CS-R02", "verdict": "待人工"},
        {"clause_code": "CS-R10", "verdict": "达标"},  # 本应达标，但 CS-R10 被豁免
        {"clause_code": "CS-R10", "verdict": "不达标"},  # 本应不达标，但 CS-R10 被豁免
    ]


def test_exempt_clause_listed_separately_and_excluded_from_rate():
    stats = compliance_with_exemptions(_rows(), ["CS-R10"])
    # CS-R01：2 达标 1 不达标，分母 3，达成率 2/3
    assert stats["CS-R01"]["达标"] == 2
    assert stats["CS-R01"]["不达标"] == 1
    assert stats["CS-R01"]["decided"] == 3
    assert stats["CS-R01"]["rate"] == pytest.approx(2 / 3, abs=1e-4)
    # CS-R02：只有待人工，分母 0
    assert stats["CS-R02"]["待人工"] == 1
    assert stats["CS-R02"]["decided"] == 0
    assert stats["CS-R02"]["rate"] == 0.0
    # CS-R10：两行都单列为「本期豁免」，不进分子也不进分母
    assert stats["CS-R10"]["本期豁免"] == 2
    assert stats["CS-R10"]["达标"] == 0
    assert stats["CS-R10"]["不达标"] == 0
    assert stats["CS-R10"]["decided"] == 0
    assert stats["CS-R10"]["rate"] == 0.0


def test_exempt_verdict_rows_counted_even_without_exemption_list():
    """结论已是「本期豁免」的行，即便不在豁免清单里也单列。"""
    rows = [{"clause_code": "CS-R01", "verdict": "本期豁免"}]
    stats = compliance_with_exemptions(rows, [])
    assert stats["CS-R01"]["本期豁免"] == 1
    assert stats["CS-R01"]["decided"] == 0


def test_exemption_helper_accepts_exemption_objects():
    stats = compliance_with_exemptions(_rows(), [Exemption("CS-R10", VALID_REASON)])
    assert stats["CS-R10"]["本期豁免"] == 2


def test_format_exemptions_visible_for_export():
    formatted = format_exemptions([Exemption("CS-R10", VALID_REASON)])
    assert formatted == [
        {"clause_code": "CS-R10", "reason": VALID_REASON, "verdict": "本期豁免"}
    ]