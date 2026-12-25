"""金标准夹具的一致性测试。

金标准是「判得对」的唯一证据，也是防止自证循环的底线。这里守四条：

1. **规模与结构**：用例 ≥60 例、负样本 ≥50%、负样本按「应判不出 / 应拒绝 / 应判错」三类打标、
   覆盖 ≥2 病区 × ≥2 期间、``case_id`` 不重复；
2. **依据可回指**：每条用例的依据文号、条款号、原文摘录都要能在《医疗质量安全核心制度要点》
   原文里对上（夹具里的依据不是装饰字段）；
3. **来源是人**：``annotation_source`` 恒为人工评审、每例有标注人角色与标注时间、
   带人工判读理由；**夹具不得由规则生成器产出** —— 生成器按规则造数、规则当然全过；
4. **数据集隔离**：``tests/gold/`` 与 ``tests/stress/``、``tests/scale/`` 物理分开。
"""

from __future__ import annotations

import json
import pathlib

import pytest

from core_system_check.gold.schema import (
    ANNOTATION_SOURCE,
    ANNOTATOR_ROLES,
    GOLD_VERDICTS,
    NEGATIVE_KINDS,
    GoldFixtureError,
    load_basis_index,
    load_gold_cases,
    summarize,
)

ROOT = pathlib.Path(__file__).resolve().parent.parent
GOLD_DIR = ROOT / "tests" / "gold"
CASES_DIR = GOLD_DIR / "cases"

MIN_CASES = 60
MIN_NEGATIVE_RATIO = 0.5


@pytest.fixture(scope="module")
def basis_index():
    return load_basis_index()


@pytest.fixture(scope="module")
def cases(basis_index):
    return load_gold_cases(GOLD_DIR, basis_index=basis_index)


@pytest.fixture(scope="module")
def stats(cases):
    return summarize(cases)


def test_fixture_directory_layout():
    """夹具目录结构固定：README + cases/*.json，且与 stress / scale 物理分开。"""
    assert (GOLD_DIR / "README.md").exists(), "tests/gold/README.md 必须说明标注口径"
    files = sorted(CASES_DIR.glob("*.json"))
    assert files, "tests/gold/cases/ 下必须有会话文件"
    for path in files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(payload.get("cases"), list), f"{path.name} 缺少 cases 数组"
        assert payload.get("session_id"), f"{path.name} 缺少 session_id"
        assert payload.get("annotation_note"), f"{path.name} 缺少标注说明"

    # 数据集隔离：金标准与压力集、规模底座分属不同目录
    assert GOLD_DIR.name == "gold"
    for sibling in ("stress", "scale"):
        other = ROOT / "tests" / sibling
        assert not other.exists() or other.resolve() != GOLD_DIR.resolve()
    assert not list(CASES_DIR.glob("*stress*")), "金标准目录里不得混入压力集样本"
    assert not list(CASES_DIR.glob("*scale*")), "金标准目录里不得混入规模底座样本"


def test_scale_and_negative_ratio(stats):
    """规模 ≥60 例，负样本 ≥50%，覆盖 ≥2 病区 × ≥2 期间。"""
    assert stats["total"] >= MIN_CASES, f"用例数 {stats['total']} 少于 {MIN_CASES}"
    assert stats["negative_ratio"] >= MIN_NEGATIVE_RATIO, (
        f"负样本比例 {stats['negative_ratio']:.2%} 低于 {MIN_NEGATIVE_RATIO:.0%}"
    )
    assert len(stats["wards"]) >= 2, f"病区覆盖不足：{stats['wards']}"
    assert len(stats["periods"]) >= 2, f"期间覆盖不足：{stats['periods']}"


def test_case_ids_unique(cases):
    """case_id 全局唯一。"""
    ids = [case.case_id for case in cases]
    assert len(ids) == len(set(ids))


def test_negative_kinds_are_labelled_and_separate(cases, stats):
    """负样本按三类打标，且三类都要有样本（不能只靠某一类凑数）。"""
    by_kind = stats["negative_kinds"]
    for kind in NEGATIVE_KINDS:
        assert by_kind.get(kind, 0) > 0, f"负样本类别「{kind}」没有样本"
    for case in cases:
        if case.is_negative:
            assert case.negative_kind in NEGATIVE_KINDS
            assert case.expected_verdict in GOLD_VERDICTS
        else:
            assert case.negative_kind == ""
            assert case.expected_verdict in {"达标", "不达标"}


def test_misjudge_cases_declare_naive_verdict(cases):
    """「应判错」必须给出朴素规则会给出的结论，且与期望结论不同。"""
    for case in cases:
        if case.negative_kind == "应判错":
            assert case.naive_verdict, f"{case.case_id} 缺 naive_verdict"
            assert case.naive_verdict != case.expected_verdict, (
                f"{case.case_id} 的 naive_verdict 与期望结论相同，标注无意义"
            )


def test_basis_points_back_to_source_text(cases, basis_index):
    """每条用例的依据都必须能回指原文：条款号存在、摘录出现在该条款正文中。"""
    for case in cases:
        clause = case.expected_basis["basis_clause"]
        quote = case.expected_basis["quote"]
        assert case.expected_basis["basis_no"] == "国卫医发〔2018〕8号"
        assert basis_index.has(clause), f"{case.case_id} 的条款号 {clause} 在依据原文中查不到"
        body = basis_index.text_of(clause)
        assert quote and quote in body, (
            f"{case.case_id} 的原文摘录未出现在「{clause}」正文中"
        )


def test_annotation_provenance(cases):
    """每例都有人工标注留痕：来源恒为人工评审、带角色与时间、有判读理由。"""
    for case in cases:
        assert case.annotation_source == ANNOTATION_SOURCE, (
            f"{case.case_id} 的标注来源不是人工评审"
        )
        assert case.annotator_role in ANNOTATOR_ROLES, f"{case.case_id} 标注人角色不合规"
        assert case.annotated_at, f"{case.case_id} 缺标注时间"
        assert len(case.annotator_note) >= 20, f"{case.case_id} 的判读理由过于简略"


def test_fixtures_are_not_machine_generated(cases):
    """夹具不得由规则生成器产出（自证循环）。

    三道闸：① 标注来源恒为人工评审；② 用例编号不使用合成数据生成器的 ``SYN-`` 前缀；
    ③ 生成器脚本（若已存在）不得向 ``tests/gold`` 写数据。
    """
    for case in cases:
        assert not case.case_id.startswith("SYN-"), (
            f"{case.case_id} 使用了合成数据生成器的编号前缀"
        )
        assert case.annotation_source == ANNOTATION_SOURCE

    generator = ROOT / "scripts" / "gen_synthetic.py"
    if generator.exists():
        source = generator.read_text(encoding="utf-8")
        assert "tests/gold" not in source, "合成数据生成器不得向 tests/gold 写入数据"


def test_intentional_gaps_are_declared(cases):
    """故意缺失的字段必须写进 intentional_gaps —— 缺字段不许蒙混过关。"""
    for case in cases:
        for row in case.records:
            for field, value in row.items():
                if value in (None, ""):
                    assert field in case.intentional_gaps, (
                        f"{case.case_id} 的记录字段 {field} 为空但未在 intentional_gaps 声明"
                    )


def test_loader_rejects_malformed_case(tmp_path, basis_index):
    """加载器必须真的拦得住坏夹具（不是摆设）。"""
    bad_dir = tmp_path / "gold"
    (bad_dir / "cases").mkdir(parents=True)
    payload = {
        "session_id": "BAD",
        "annotation_note": "故意写坏的一条",
        "cases": [
            {
                "case_id": "GOLD-BAD-001",
                "clause_code": "CS-R01",
                "is_negative": True,
                "negative_kind": "应判错",
                "expected_verdict": "达标",
                "naive_verdict": "达标",
                "expected_basis": {
                    "basis_doc": "domain/corpus/records/core_systems_18_医疗质量安全核心制度要点18项全文.html",
                    "basis_no": "国卫医发〔2018〕8号",
                    "basis_clause": "二、三级查房制度（二）4",
                    "quote": "工作日每天至少查房2次",
                },
                "expected_evidence": {"must_include_record_ids": [], "must_include_text": []},
                "input": {
                    "ward_code": "WARD01",
                    "period": "2026-03",
                    "records": [
                        {
                            "record_id": "GOLD-BAD-R-001",
                            "inpatient_no": "脱敏样例-0001",
                            "ward_code": "WARD01",
                            "record_type": "查房",
                            "occurred_at": "2026-03-02 08:30",
                            "staff_id": "10023",
                            "staff_name": "张伟",
                            "staff_title": "主任医师",
                            "text": "查房：查看患者一般情况。",
                        }
                    ],
                    "duty_slots": [],
                    "operations": [],
                },
                "annotation_source": "manual_review",
                "annotator_role": "临床科室质控员",
                "annotated_at": "2026-03-09",
                "annotator_note": "这条的 naive_verdict 与期望结论相同，属于标注错误。",
                "intentional_gaps": [],
            }
        ],
    }
    (bad_dir / "cases" / "bad.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    with pytest.raises(GoldFixtureError) as excinfo:
        load_gold_cases(bad_dir, basis_index=basis_index)
    assert "GOLD-BAD-001" in str(excinfo.value)
