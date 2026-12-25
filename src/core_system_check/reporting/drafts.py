"""整改草稿按 fixability 三态分档生成（任务 41 · M-F 证据与产出）。

草稿是给科室拿去整改的文本，**必须分类清楚、责任边界清楚**：

* ``auto``（可自动整改）—— 缺要素、缺签名的**补录提示**模板：缺哪个要素 / 签名、
  建议补录动作（如 CS-R11 结论段补录、CS-R12 三要素补录、CS-R13 补签与核对）；
* ``manual``（需人工整改）—— **人工整改建议**模板：建议核查 / 建议补写 /
  建议重新组织（如补写查房记录、重新组织术前讨论），引用条款号与依据条文；
* ``exempt``（不可整改）—— **本期豁免**说明模板：豁免理由回填（豁免条目不计入
  达成率分子，更不得被写成「待整改」）。

**责任边界（spec.md §9 / 任务 9 纪律）**：草稿一律停在「待人工判定」——

* 不得自动定性为「不达标」，正文禁止出现「已构成违规 / 违法 / 失职」等定性表述
  （:data:`FORBIDDEN_PATTERNS` 黑名单，生成后经 :func:`scan_forbidden` 扫描）；
* 一律写成「建议核查 / 建议补录 / 建议补写」，**不替科室写好结论让人直接签**；
* 生成函数是**纯函数**：无状态机副作用，不 import store / workflow，不推进批次状态
  （测试断言）。

**草稿可编辑、修改留痕**：:class:`DraftRevision`（draft_id / editor / edited_at /
before / after / reason）+ :class:`DraftRevisionStore`（JSON 落盘、只增不改），
质控员修改后历史可查、原稿可回溯。
"""

from __future__ import annotations

import json
import pathlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, Optional, Sequence

from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VerdictRow,
)

# ---------------------------------------------------------------------------
# 三态分档
# ---------------------------------------------------------------------------

#: fixability 三态 → 草稿档名（catalog.FIXABILITY_STATES 同序）。
FIXABILITY_BUCKETS: dict[str, str] = {
    "auto": "可自动整改",
    "manual": "需人工整改",
    "exempt": "不可整改（本期豁免）",
}

#: 草稿状态固定值：一律停在「待人工判定」，不得自动定性。
DRAFT_STATUS_PENDING = "待人工判定"

#: 定性表述黑名单（正则）：草稿正文不得命中任何一条。
FORBIDDEN_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"已构成违规",
        r"构成违规",
        r"违法",
        r"失职",
        r"渎职",
        r"犯罪",
        r"违规事实",
        r"追责",
        r"处分决定",
        r"认定.{0,4}不达标",
    )
)


def scan_forbidden(text: str) -> list[str]:
    """扫描文本中的定性违规表述，返回命中的黑名单片段（空列表 = 干净）。"""
    hits: list[str] = []
    for pattern in FORBIDDEN_PATTERNS:
        match = pattern.search(text)
        if match:
            hits.append(match.group(0))
    return hits


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 草稿模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DraftEvidenceRef:
    """草稿引用的证据定位（回指原始记录：record_id + 源文件 + 行号）。"""

    record_id: str
    source_file: str
    line_no: int
    text: str = ""


@dataclass(frozen=True)
class RectificationDraft:
    """一条整改草稿（按 fixability 三态分档；状态一律「待人工判定」）。"""

    draft_id: str
    clause_code: str
    fixability: str
    bucket: str
    title: str
    body: str
    #: 依据引用三件套：文号 + 条款 + 条文摘要（每条草稿必引）。
    basis_no: str
    basis_clause: str
    basis_summary: str
    ward_code: str = ""
    staff_id: str = ""
    subject_id: str = ""
    status: str = DRAFT_STATUS_PENDING
    evidence_refs: tuple[DraftEvidenceRef, ...] = ()

    def full_text(self) -> str:
        """草稿全文（标题 + 正文 + 依据引用），黑名单扫描用这个。"""
        basis = f"依据：{self.basis_no} · {self.basis_clause}「{self.basis_summary}」"
        return f"{self.title}\n{self.body}\n{basis}"


# ---------------------------------------------------------------------------
# 三态模板
# ---------------------------------------------------------------------------


def _missing_elements(row: VerdictRow) -> str:
    """要素清单（element_completeness 的 threshold 是要素名列表）。"""
    if isinstance(row.threshold, (list, tuple)) and row.threshold:
        return "、".join(str(item) for item in row.threshold)
    return "缺失要素（见底稿阈值列）"


def _exemption_reason(row: VerdictRow) -> str:
    """豁免理由回填：流水线把批次豁免理由落在 operator_params["豁免依据"]。"""
    reason = str(row.operator_params.get("豁免依据", "") or "").strip()
    if reason:
        return reason
    if row.reason_code:
        return f"批次豁免（原因码 {row.reason_code}，详见底稿）"
    return "批次豁免（理由待质控员回填——豁免必须留理由）"


def _auto_template(row: VerdictRow) -> tuple[str, str]:
    """可自动整改档：补录提示模板（缺什么、建议补录什么、留人工确认）。"""
    elements = _missing_elements(row)
    title = f"【补录提示】{row.clause_code} 文书要素缺口"
    body = (
        f"依据条款「{row.basis_clause}」核查发现本条记录存在文书要素缺口"
        f"（涉及要素：{elements}）。\n"
        f"建议补录动作：请对应医师在原始记录中补全上述要素后重新提交核查；"
        f"系统仅给出补录提示，**补录内容以医师本人确认为准，不得代填代签**。\n"
        f"本提示不改变判定结论，最终结论待人工判定。"
    )
    return title, body


def _manual_template(row: VerdictRow) -> tuple[str, str]:
    """需人工整改档：人工整改建议模板（建议核查 / 补写 / 重新组织）。"""
    title = f"【人工整改建议】{row.clause_code} 执行缺口"
    body = (
        f"依据条款「{row.basis_clause}」核查发现本条记录可能未达制度要求。\n"
        f"建议动作（由科室人工核实，系统不自动定性）：\n"
        f"  1. 建议核查原始执行记录与排班 / 手术台账，确认执行情况；\n"
        f"  2. 属记录缺漏的，建议补写相应查房 / 讨论 / 处置记录；\n"
        f"  3. 属执行缺口的（如术前讨论未组织），建议重新组织并留痕。\n"
        f"以上均为整改建议，**结论待人工判定**，整改情况由质控员复核后登记。"
    )
    return title, body


def _exempt_template(row: VerdictRow) -> tuple[str, str]:
    """不可整改档（本期豁免）：豁免说明模板，理由回填，不计入达成率分子。"""
    reason = _exemption_reason(row)
    title = f"【本期豁免说明】{row.clause_code}"
    body = (
        f"本条款本期按批次豁免处理，**不属于整改范围**。\n"
        f"豁免理由（回填自批次豁免登记）：{reason}\n"
        f"豁免条目不计入达成率分子，也不进分母；豁免的合规性由质控科抽查。"
    )
    return title, body


_TEMPLATES = {
    "auto": _auto_template,
    "manual": _manual_template,
    "exempt": _exempt_template,
}


def generate_draft(row: VerdictRow, draft_id: Optional[str] = None) -> RectificationDraft:
    """单条判定行 → 整改草稿（按 ``row.fixability`` 分档；纯函数，无副作用）。

    verdict=本期豁免 的行一律走 ``exempt`` 档（豁免不是整改项，即使条款目录的
    fixability 不是 exempt）。
    """
    fixability = "exempt" if row.verdict == VERDICT_EXEMPT else row.fixability
    if fixability not in _TEMPLATES:
        raise ValueError(f"未知 fixability「{fixability}」：只支持 {sorted(_TEMPLATES)}")
    title, body = _TEMPLATES[fixability](row)
    evidence_refs = tuple(
        DraftEvidenceRef(
            record_id=ref.record_id,
            source_file=ref.source_file,
            line_no=ref.line_no,
            text=ref.text[:120],
        )
        for ref in row.evidence
    )
    return RectificationDraft(
        draft_id=draft_id or f"DRAFT-{row.clause_code}-{row.ward_code}-{row.staff_id}",
        clause_code=row.clause_code,
        fixability=fixability,
        bucket=FIXABILITY_BUCKETS[fixability],
        title=title,
        body=body,
        basis_no=row.basis_no,
        basis_clause=row.basis_clause,
        basis_summary=row.basis_text,
        ward_code=row.ward_code,
        staff_id=row.staff_id,
        subject_id=row.subject_id,
        status=DRAFT_STATUS_PENDING,
        evidence_refs=evidence_refs,
    )


def generate_drafts(
    rows: Iterable[VerdictRow],
    *,
    only_fixability: Optional[Sequence[str]] = None,
) -> list[RectificationDraft]:
    """判定行集合 → 三态分档的整改草稿列表。

    * 豁免行（verdict=本期豁免）一律走 ``exempt`` 档，即使 fixability 不是 exempt；
    * ``only_fixability`` 可只生成某一档（测试交叉断言用）；
    * 草稿状态一律「待人工判定」；生成过程不读写任何状态库（无副作用）。
    """
    drafts: list[RectificationDraft] = []
    seen: set[str] = set()
    for row in rows:
        if not row.clause_code:
            continue  # 拒判行不出整改草稿（先走人工补数）
        fixability = "exempt" if row.verdict == VERDICT_EXEMPT else row.fixability
        if only_fixability and fixability not in only_fixability:
            continue
        draft = generate_draft(row)
        if draft.draft_id in seen:
            # 同一条款同病区同医师的重复行只出一稿（避免草稿噪音）
            continue
        seen.add(draft.draft_id)
        drafts.append(draft)
    return drafts


def drafts_as_payload(rows: Iterable[VerdictRow]) -> list[dict]:
    """判定行 → 写回 body ``rectification_drafts`` 字段的适配（生产接线）。

    契约见 ``workflow/writeback.py`` 的 ``DraftProvider``：``(rows) -> Iterable[Mapping]``。
    :class:`RectificationDraft` 是 dataclass，用 ``dataclasses.asdict`` 展开
    （嵌套 ``evidence_refs`` 一并递归）。界面写回与 CLI 重放共用本函数。
    """
    import dataclasses

    return [dataclasses.asdict(draft) for draft in generate_drafts(rows)]


# ---------------------------------------------------------------------------
# 修改留痕（DraftRevision + JSON 落盘仓储，只增不改）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DraftRevision:
    """一次草稿修改留痕：谁改的、改了什么、为什么改。"""

    draft_id: str
    editor: str
    edited_at: str
    before: str
    after: str
    reason: str


class DraftRevisionStore:
    """草稿与修改历史的 JSON 落盘仓储（append-only）。

    草稿可编辑：质控员修改后进入确认流程；每次修改追加一条
    :class:`DraftRevision`，**原稿与历史永远可回溯**（本类不提供改写 /
    删除接口，与 AuditRepository 同一纪律）。
    """

    def __init__(self, path: str | pathlib.Path) -> None:
        self._path = pathlib.Path(path)
        self._drafts: dict[str, dict] = {}
        self._revisions: list[dict] = []
        if self._path.exists():
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._drafts = dict(raw.get("drafts", {}))
            self._revisions = list(raw.get("revisions", []))

    # --- 草稿存取 ---

    def save_draft(self, draft: RectificationDraft) -> None:
        """登记草稿（同 draft_id 覆盖正文登记，但**不动修改历史**）。"""
        hits = scan_forbidden(draft.full_text())
        if hits:
            raise ValueError(f"草稿含定性违规表述，拒绝落盘：{hits}")
        self._drafts[draft.draft_id] = {
            "draft_id": draft.draft_id,
            "clause_code": draft.clause_code,
            "fixability": draft.fixability,
            "bucket": draft.bucket,
            "title": draft.title,
            "body": draft.body,
            "basis_no": draft.basis_no,
            "basis_clause": draft.basis_clause,
            "basis_summary": draft.basis_summary,
            "status": draft.status,
        }
        self._flush()

    def save_drafts(self, drafts: Iterable[RectificationDraft]) -> None:
        for draft in drafts:
            self.save_draft(draft)

    def get_draft(self, draft_id: str) -> Optional[dict]:
        return self._drafts.get(draft_id)

    def list_drafts(self) -> list[dict]:
        return list(self._drafts.values())

    # --- 修改留痕 ---

    def edit(self, draft_id: str, new_body: str, editor: str, reason: str) -> DraftRevision:
        """质控员修改草稿正文：留痕一条 DraftRevision（before / after 可回溯）。"""
        draft = self._drafts.get(draft_id)
        if draft is None:
            raise KeyError(f"草稿不存在：{draft_id}")
        if not editor or not str(editor).strip():
            raise ValueError("editor 不得为空（修改必须落到人）")
        if not reason or not str(reason).strip():
            raise ValueError("reason 不得为空（修改必须说明理由）")
        if scan_forbidden(new_body):
            raise ValueError(f"修改后的草稿含定性违规表述，拒绝：{scan_forbidden(new_body)}")
        revision = DraftRevision(
            draft_id=draft_id,
            editor=editor,
            edited_at=_now_iso(),
            before=draft["body"],
            after=new_body,
            reason=reason,
        )
        draft["body"] = new_body
        self._revisions.append(
            {
                "draft_id": revision.draft_id,
                "editor": revision.editor,
                "edited_at": revision.edited_at,
                "before": revision.before,
                "after": revision.after,
                "reason": revision.reason,
            }
        )
        self._flush()
        return revision

    def history(self, draft_id: str) -> list[DraftRevision]:
        """某草稿的全部修改历史（按登记顺序）。"""
        return [
            DraftRevision(
                draft_id=item["draft_id"],
                editor=item["editor"],
                edited_at=item["edited_at"],
                before=item["before"],
                after=item["after"],
                reason=item["reason"],
            )
            for item in self._revisions
            if item["draft_id"] == draft_id
        ]

    def _flush(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"drafts": self._drafts, "revisions": self._revisions}
        self._path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True),
            encoding="utf-8",
        )


__all__ = [
    "DRAFT_STATUS_PENDING",
    "FIXABILITY_BUCKETS",
    "FORBIDDEN_PATTERNS",
    "DraftEvidenceRef",
    "DraftRevision",
    "DraftRevisionStore",
    "RectificationDraft",
    "generate_draft",
    "generate_drafts",
    "scan_forbidden",
]