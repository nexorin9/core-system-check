"""整改草稿测试（任务 41 · M-F 证据与产出）。

守四件事：

* 三态模板分别生成且**互不串用**（auto 草稿不含人工整改文案、exempt 不含补录
  提示、manual 不含豁免说明等交叉断言）；
* 草稿文本无定性违规表述（黑名单正则扫描）；
* 草稿状态一律「待人工判定」，生成函数无状态机副作用（批次状态不动、不写库）；
* 草稿修改留痕可查（编辑两次 → 历史两条且原稿可回溯）。
"""

from __future__ import annotations

import pathlib
import sqlite3

import pytest

from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    EvidenceRef,
    VerdictRow,
)
from core_system_check.reporting import drafts as drafts_mod
from core_system_check.reporting.drafts import (
    DRAFT_STATUS_PENDING,
    DraftRevisionStore,
    generate_draft,
    generate_drafts,
    scan_forbidden,
)
from core_system_check.store.db import init_db
from core_system_check.store.repo import (
    BatchRepository,
    batch_ref_of,
)

DRAFTS_SOURCE = (
    pathlib.Path(__file__).resolve().parents[1]
    / "src"
    / "core_system_check"
    / "reporting"
    / "drafts.py"
)


def _row(
    clause_code: str,
    fixability: str,
    verdict: str = VERDICT_FAIL,
    threshold=None,
    operator_params: dict | None = None,
    evidence: tuple = (),
) -> VerdictRow:
    return VerdictRow(
        clause_code=clause_code,
        basis_doc="domain/corpus/records/core_systems_18.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="依据条款占位",
        basis_text="依据条文摘要占位",
        ward_code="WARD01",
        staff_id="10023",
        staff_name="张伟",
        day=None,
        is_workday=True,
        verdict=verdict,
        reason_code="R01",
        observed_count=1,
        threshold=threshold if threshold is not None else 2,
        fixability=fixability,
        rule_set_version="v1",
        source_file="tests/samples/ward_round_export.csv",
        evidence=evidence,
        operator_params=operator_params or {},
    )


AUTO_ROW = _row("CS-R12", "auto", threshold=["人员", "时间", "内容"])
MANUAL_ROW = _row("CS-R01", "manual")
EXEMPT_ROW = _row(
    "CS-R10",
    "exempt",
    verdict=VERDICT_EXEMPT,
    operator_params={"豁免依据": "批次豁免：急诊手术按制度豁免术前讨论"},
)


# ---------------------------------------------------------------------------
# 三态分档生成 + 互不串用
# ---------------------------------------------------------------------------


def test_three_buckets_generated():
    drafts = generate_drafts([AUTO_ROW, MANUAL_ROW, EXEMPT_ROW])
    assert len(drafts) == 3
    by_fix = {d.fixability: d for d in drafts}
    assert set(by_fix) == {"auto", "manual", "exempt"}
    assert by_fix["auto"].bucket == "可自动整改"
    assert by_fix["manual"].bucket == "需人工整改"
    assert by_fix["exempt"].bucket == "不可整改（本期豁免）"


def test_auto_draft_is_supplement_prompt_not_manual_text():
    draft = generate_draft(AUTO_ROW)
    assert "补录" in draft.body
    assert "要素" in draft.body
    # 人工整改档专属文案不得串入 auto 档
    assert "建议重新组织" not in draft.body
    assert "本期豁免" not in draft.body
    assert "不属于整改范围" not in draft.body


def test_manual_draft_is_suggestion_not_auto_prompt():
    draft = generate_draft(MANUAL_ROW)
    assert "建议核查" in draft.body
    assert "建议补写" in draft.body or "补写" in draft.body
    assert "重新组织" in draft.body
    # auto 档专属的补录提示文案不得串入 manual 档
    assert "【补录提示】" not in draft.title
    assert "本期豁免" not in draft.body


def test_exempt_draft_is_exemption_note_not_rectification():
    draft = generate_draft(EXEMPT_ROW)
    assert "本期豁免" in draft.title
    assert "不属于整改范围" in draft.body
    # 豁免理由回填
    assert "急诊手术按制度豁免术前讨论" in draft.body
    # 补录提示 / 人工整改建议文案不得串入 exempt 档
    assert "建议补录" not in draft.body
    assert "建议核查" not in draft.body
    assert "重新组织" not in draft.body


def test_exempt_verdict_forces_exempt_bucket():
    """verdict=本期豁免 的行即使 fixability 不是 exempt 也走豁免档。"""
    row = _row("CS-R10", "manual", verdict=VERDICT_EXEMPT,
               operator_params={"豁免依据": "批次豁免：急诊手术豁免"})
    draft = generate_draft(row)
    assert draft.fixability == "exempt"
    assert draft.bucket == "不可整改（本期豁免）"


def test_draft_cites_clause_and_basis():
    """每条草稿引用条款号与依据条文（basis_no + basis_clause + 条文摘要）。"""
    for row in (AUTO_ROW, MANUAL_ROW, EXEMPT_ROW):
        draft = generate_draft(row)
        assert draft.clause_code in draft.full_text()
        assert draft.basis_no in draft.full_text()
        assert draft.basis_clause in draft.full_text()
        assert draft.basis_summary in draft.full_text()


def test_only_fixability_filter():
    drafts = generate_drafts([AUTO_ROW, MANUAL_ROW, EXEMPT_ROW], only_fixability=["auto"])
    assert len(drafts) == 1 and drafts[0].fixability == "auto"


def test_reject_rows_do_not_get_drafts():
    """拒判行（条款号空）不出整改草稿。"""
    reject = _row("", "manual")
    assert generate_drafts([reject]) == []


# ---------------------------------------------------------------------------
# 责任边界：黑名单 + 待人工判定 + 无副作用
# ---------------------------------------------------------------------------


def test_all_drafts_clean_of_forbidden_characterizations():
    drafts = generate_drafts([AUTO_ROW, MANUAL_ROW, EXEMPT_ROW])
    for draft in drafts:
        assert scan_forbidden(draft.full_text()) == [], f"{draft.draft_id} 含定性表述"
        assert draft.status == DRAFT_STATUS_PENDING
        # 不得自动定性为「不达标」，也不得替科室写结论
        assert "已构成违规" not in draft.body
        assert "违法" not in draft.body
        assert "失职" not in draft.body


def test_scan_forbidden_detects_blacklist():
    hits = scan_forbidden("该行为已构成违规")
    assert "已构成违规" in hits
    assert scan_forbidden("涉嫌违法") == ["违法"]
    assert scan_forbidden("属失职行为") == ["失职"]
    assert scan_forbidden("建议核查并补录") == []


def test_generation_has_no_state_side_effects(tmp_path):
    """生成草稿不推进批次状态、不写任何库（纯函数）。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    repo = BatchRepository(conn)
    ref = batch_ref_of("WARD01", "2026-03", "v1")
    repo.get_or_create("WARD01", "2026-03", "v1")
    conn.commit()
    before = repo.get(ref).state

    drafts = generate_drafts([AUTO_ROW, MANUAL_ROW, EXEMPT_ROW])
    assert len(drafts) == 3
    # 状态不动、库无新写入
    assert repo.get(ref).state == before
    assert conn.execute("SELECT COUNT(*) AS n FROM batches").fetchone()["n"] == 1

    # 源码层面：drafts 模块不 import 状态库 / 工作流（无状态机依赖）。
    # 只扫描 import 语句行，避免文档字符串里提到 "store / workflow" 造成误报。
    source = DRAFTS_SOURCE.read_text(encoding="utf-8")
    import_lines = [
        line for line in source.splitlines()
        if line.strip().startswith(("import ", "from "))
    ]
    joined = "\n".join(import_lines)
    assert "core_system_check.store" not in joined
    assert "workflow" not in joined


def test_save_draft_rejects_forbidden_text(tmp_path):
    store = DraftRevisionStore(tmp_path / "drafts.json")
    bad = generate_draft(AUTO_ROW)
    object.__setattr__(bad, "body", "该行为已构成违规，应当追责")
    with pytest.raises(ValueError):
        store.save_draft(bad)


# ---------------------------------------------------------------------------
# 修改留痕
# ---------------------------------------------------------------------------


def test_revision_history_traceable(tmp_path):
    """编辑两次 → 历史两条，原稿与每次改动可回溯。"""
    store = DraftRevisionStore(tmp_path / "drafts.json")
    draft = generate_draft(MANUAL_ROW)
    store.save_draft(draft)
    original_body = draft.body

    store.edit(draft.draft_id, "建议核查后排班系统补录排班依据。", editor="质控员-李", reason="措辞收敛")
    store.edit(
        draft.draft_id,
        "建议核查原始记录；如属记录缺漏，建议补写并留痕。",
        editor="质控员-王",
        reason="补充补写动作",
    )

    history = store.history(draft.draft_id)
    assert len(history) == 2
    assert history[0].before == original_body
    assert history[0].editor == "质控员-李"
    assert history[1].before == history[0].after  # 第二次修改的原稿 = 第一次的改后稿
    assert history[1].after == store.get_draft(draft.draft_id)["body"]
    # 落盘重载后历史仍在（原稿可回溯）
    reloaded = DraftRevisionStore(tmp_path / "drafts.json")
    assert len(reloaded.history(draft.draft_id)) == 2


def test_edit_requires_editor_and_reason(tmp_path):
    store = DraftRevisionStore(tmp_path / "drafts.json")
    draft = generate_draft(AUTO_ROW)
    store.save_draft(draft)
    with pytest.raises(ValueError):
        store.edit(draft.draft_id, "新正文", editor="", reason="有理由")
    with pytest.raises(ValueError):
        store.edit(draft.draft_id, "新正文", editor="质控员", reason="")
    with pytest.raises(KeyError):
        store.edit("DRAFT-NOT-EXIST", "新正文", editor="质控员", reason="有理由")


def test_evidence_refs_carry_record_locator():
    """草稿带证据定位（record_id + 源文件 + 行号），可回指原始记录。"""
    row = _row(
        "CS-R12",
        "auto",
        threshold=["人员", "时间", "内容"],
        evidence=(EvidenceRef("tests/samples/ward_round_export.csv", 6, "危急值处置登记", "RD20260302006"),),
    )
    draft = generate_draft(row)
    assert draft.evidence_refs[0].record_id == "RD20260302006"
    assert draft.evidence_refs[0].line_no == 6