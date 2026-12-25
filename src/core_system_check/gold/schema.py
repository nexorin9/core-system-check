"""金标准夹具的 schema、加载与校验。

金标准是「判得对」的唯一证据，也是防止自证循环的底线：

* 夹具由**人工**逐条读原始导出后标注（``annotation_source`` 恒为 ``manual_review``）；
* **禁止**由规则生成器产出 —— 生成器按规则造数、规则当然全过，那是拿自己的答案给自己判卷；
* 合成压力集另放 ``tests/stress/``，规模底座另放 ``tests/scale/``，三者物理分开。

校验在**加载时**完成，错误带用例号与字段名，不留到对拍阶段才发现：

* 必填字段逐个非空，``case_id`` 全局唯一；
* ``expected_basis`` 必须能**回指依据原文**：文号对得上、条款号在依据索引里、
  原文摘录确实出现在该条款正文中；
* 负样本比例与三类打标（应判不出 / 应拒绝 / 应判错）自洽：
  「应判错」必须给出朴素规则会给出的结论，且与期望结论不同；
* 故意缺失的字段必须在 ``intentional_gaps`` 里声明 —— 缺字段不许蒙混过关。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import pathlib
import re
from typing import Any, Iterable, Optional, Sequence

# ---------------------------------------------------------------------------
# 词表
# ---------------------------------------------------------------------------

VERDICT_PASS = "达标"
VERDICT_FAIL = "不达标"
VERDICT_PENDING = "待人工"
VERDICT_EXEMPT = "本期豁免"

#: 金标准允许的结论取值。「本期豁免」是条款在该情形下不适用的结论（不进达成率分子）。
GOLD_VERDICTS = (VERDICT_PASS, VERDICT_FAIL, VERDICT_PENDING, VERDICT_EXEMPT)

#: 负样本三类打标。
NEG_UNDECIDABLE = "应判不出"
NEG_REJECT = "应拒绝"
NEG_MISJUDGE = "应判错"
NEGATIVE_KINDS = (NEG_UNDECIDABLE, NEG_REJECT, NEG_MISJUDGE)

#: 每一类负样本允许的期望结论。
#:   应判不出 —— 输入不足以判定，程序应停在「待人工」或标「本期豁免」；
#:   应拒绝 —— 该记录 / 该声明不成立，不得作为证据，程序应产出拒判（待人工）；
#:   应判错 —— 朴素规则会给相反结论，程序须给出确定结论。
NEGATIVE_VERDICT_RULES: dict[str, tuple[str, ...]] = {
    NEG_UNDECIDABLE: (VERDICT_PENDING, VERDICT_EXEMPT),
    NEG_REJECT: (VERDICT_PENDING,),
    NEG_MISJUDGE: (VERDICT_PASS, VERDICT_FAIL),
}

#: 允许的标注人角色（科室质控员 / 科主任 / 医务科质控岗 / 质控科院级质控数据岗）。
ANNOTATOR_ROLES = (
    "临床科室质控员",
    "科主任",
    "医务科质控岗",
    "质控科院级质控数据岗",
)

#: 标注来源。恒为人工评审 —— 出现别的值即说明夹具来源可疑。
ANNOTATION_SOURCE = "manual_review"

#: 依据文号（国卫医发〔2018〕8号《医疗质量安全核心制度要点》）。
BASIS_DOC_NO = "国卫医发〔2018〕8号"

#: 依据正文（产品自带，供回指校验与离线查阅）。
BASIS_TEXT_PATH = pathlib.Path(__file__).resolve().parents[1] / "clauses" / "basis" / "core_systems_18.txt"

_CASE_ID_RE = re.compile(r"^GOLD-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$")
_HEADING_RE = re.compile(r"^([一二三四五六七八九十]+)、\s*(.+制度)$")
_SECTION_RE = re.compile(r"^（([一二三四五六七八九十]+)）\s*(\S+)$")
_ITEM_RE = re.compile(r"^(\d+)\.(.+)$")

#: 病区执行记录必填字段（任一为空必须写进 intentional_gaps）。
RECORD_FIELDS = (
    "record_id",
    "inpatient_no",
    "ward_code",
    "record_type",
    "occurred_at",
    "staff_id",
    "staff_name",
    "staff_title",
    "text",
)
#: 排班槽位必填字段。
SLOT_FIELDS = ("day", "staff_id", "staff_name", "staff_level", "is_workday", "shift")
#: 手术事件必填字段。
OPERATION_FIELDS = ("operation_no", "staff_id", "started_at", "ended_at", "is_emergency")


class GoldFixtureError(ValueError):
    """金标准夹具不合规。消息里必须带用例号与具体字段。"""


def _next_body_line(lines: Sequence[str], index: int) -> str:
    """取下一条非空正文行（用于「（一）定义」的正文）。"""
    for line in lines[index + 1 :]:
        if line:
            return line
    return ""


# ---------------------------------------------------------------------------
# 依据索引
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class BasisClause:
    """依据正文里的一条：制度 → 节 → 条款项。"""

    institution: str
    section: str
    item: str
    text: str

    @property
    def cite(self) -> str:
        """条款号，形如「二、三级查房制度（二）4」。"""
        return f"{self.institution}（{self.section}）{self.item}"


class BasisIndex:
    """把依据正文解析成「条款号 → 条款正文」的索引。

    校验夹具的依据时用得上：夹具写的原文摘录，必须**真的**出现在它声称的条款里，
    否则「依据」就只是装饰字段 —— 科主任追问「凭什么判我科室不达标」时答不上来。
    """

    def __init__(self, text: str, doc_no: str = BASIS_DOC_NO) -> None:
        self.doc_no = doc_no
        self.text = text
        self.clauses: dict[str, BasisClause] = {}
        self._parse(text)

    def _parse(self, text: str) -> None:
        institution = ""
        section = ""
        lines = [line.strip() for line in text.splitlines()]
        for index, line in enumerate(lines):
            if not line or line.startswith("#"):
                continue
            heading = _HEADING_RE.match(line)
            if heading:
                institution = heading.group(0)
                section = ""
                continue
            marker = _SECTION_RE.match(line)
            if marker and len(marker.group(1)) <= 3:
                section = marker.group(1)
                label = marker.group(2)
                if label in {"定义", "基本要求"}:
                    cite = f"{institution}（{section}）{label}"
                    body = ""
                    if label == "定义":
                        # 定义正文是紧随其后的一整行（非编号条款项）
                        body = _next_body_line(lines, index)
                    self.clauses[cite] = BasisClause(institution, section, label, body)
                continue
            item = _ITEM_RE.match(line)
            if item and institution and section:
                cite = f"{institution}（{section}）{item.group(1)}"
                self.clauses[cite] = BasisClause(institution, section, item.group(1), item.group(2).strip())

    def has(self, cite: str) -> bool:
        return cite in self.clauses

    def text_of(self, cite: str) -> str:
        clause = self.clauses.get(cite)
        return clause.text if clause else ""

    def cite_of(self, institution: str, section: str, item: str) -> str:
        return f"{institution}（{section}）{item}"


def load_basis_index(path: Optional[pathlib.Path] = None) -> BasisIndex:
    """载入产品自带的依据正文索引。"""
    target = pathlib.Path(path) if path is not None else BASIS_TEXT_PATH
    if not target.exists():
        raise GoldFixtureError(f"依据正文缺失：{target}")
    return BasisIndex(target.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 夹具数据模型
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class GoldEvidence:
    """期望的证据。

    ``must_include_record_ids`` —— 证据应指向哪些记录；
    ``must_include_text`` —— 证据原文里应出现的片段（在输入记录正文中确实存在）；
    ``expect_roster_evidence`` —— 证据应指向排班行（例如当日无查房记录）。
    """

    must_include_record_ids: tuple[str, ...] = ()
    must_include_text: tuple[str, ...] = ()
    expect_roster_evidence: bool = False

    @property
    def is_empty(self) -> bool:
        return not (
            self.must_include_record_ids
            or self.must_include_text
            or self.expect_roster_evidence
        )


@dataclasses.dataclass(frozen=True)
class GoldCase:
    """一条金标准用例。"""

    case_id: str
    clause_code: str
    is_negative: bool
    negative_kind: str
    expected_verdict: str
    expected_basis: dict
    expected_evidence: GoldEvidence
    input: dict
    annotation_source: str
    annotator_role: str
    annotated_at: str
    annotator_note: str
    naive_verdict: str = ""
    intentional_gaps: tuple[str, ...] = ()
    session_id: str = ""

    @property
    def ward_code(self) -> str:
        return str(self.input.get("ward_code", ""))

    @property
    def period(self) -> str:
        return str(self.input.get("period", ""))

    @property
    def records(self) -> list[dict]:
        return list(self.input.get("records", []))

    @property
    def duty_slots(self) -> list[dict]:
        return list(self.input.get("duty_slots", []))

    @property
    def operations(self) -> list[dict]:
        return list(self.input.get("operations", []))


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


def _require_text(value: Any, case_id: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GoldFixtureError(f"{case_id}：字段 {field} 必须为非空字符串")
    return value.strip()


def _require_bool(value: Any, case_id: str, field: str) -> bool:
    if not isinstance(value, bool):
        raise GoldFixtureError(f"{case_id}：字段 {field} 必须为布尔值（true / false）")
    return value


def _validate_gaps(
    rows: Sequence[dict],
    required: Sequence[str],
    gaps: set[str],
    case_id: str,
    label: str,
) -> None:
    for row in rows:
        for field in required:
            if row.get(field) in (None, "") and field not in gaps:
                raise GoldFixtureError(
                    f"{case_id}：{label} 字段 {field} 为空 —— 故意缺失的字段必须写进 intentional_gaps"
                )


def _validate_case(
    raw: dict,
    case_id_hint: str,
    basis_index: Optional[BasisIndex],
) -> GoldCase:
    if not isinstance(raw, dict):
        raise GoldFixtureError(f"{case_id_hint}：用例必须是 JSON 对象")

    case_id = _require_text(raw.get("case_id"), case_id_hint, "case_id")
    if not _CASE_ID_RE.match(case_id):
        raise GoldFixtureError(f"{case_id}：case_id 形如 GOLD-S1-001（大写字母 / 数字 / 连字符）")
    clause_code = _require_text(raw.get("clause_code"), case_id, "clause_code")
    is_negative = _require_bool(raw.get("is_negative"), case_id, "is_negative")
    negative_kind = raw.get("negative_kind", "")
    if not isinstance(negative_kind, str):
        raise GoldFixtureError(f"{case_id}：字段 negative_kind 必须为字符串")
    negative_kind = negative_kind.strip()
    expected_verdict = _require_text(raw.get("expected_verdict"), case_id, "expected_verdict")
    if expected_verdict not in GOLD_VERDICTS:
        raise GoldFixtureError(
            f"{case_id}：expected_verdict「{expected_verdict}」不在 {GOLD_VERDICTS} 之内"
        )

    if is_negative:
        if negative_kind not in NEGATIVE_KINDS:
            raise GoldFixtureError(
                f"{case_id}：负样本必须打标为 {NEGATIVE_KINDS} 之一，实际「{negative_kind}」"
            )
        allowed = NEGATIVE_VERDICT_RULES[negative_kind]
        if expected_verdict not in allowed:
            raise GoldFixtureError(
                f"{case_id}：负样本「{negative_kind}」的期望结论应为 {allowed} 之一，实际「{expected_verdict}」"
            )
    else:
        if negative_kind:
            raise GoldFixtureError(f"{case_id}：正样本不得带 negative_kind")
        if expected_verdict not in (VERDICT_PASS, VERDICT_FAIL):
            raise GoldFixtureError(
                f"{case_id}：正样本须给出确定结论（达标 / 不达标），实际「{expected_verdict}」"
            )

    naive_verdict = raw.get("naive_verdict", "")
    if not isinstance(naive_verdict, str):
        raise GoldFixtureError(f"{case_id}：字段 naive_verdict 必须为字符串")
    naive_verdict = naive_verdict.strip()
    if negative_kind == NEG_MISJUDGE:
        if not naive_verdict:
            raise GoldFixtureError(
                f"{case_id}：「应判错」用例必须给出朴素规则会给出的结论（naive_verdict）"
            )
        if naive_verdict == expected_verdict:
            raise GoldFixtureError(
                f"{case_id}：「应判错」用例的 naive_verdict 必须与期望结论不同"
            )
    elif naive_verdict:
        raise GoldFixtureError(f"{case_id}：仅「应判错」用例可带 naive_verdict")

    # --- 依据回指 -------------------------------------------------------
    basis = raw.get("expected_basis")
    if not isinstance(basis, dict):
        raise GoldFixtureError(f"{case_id}：expected_basis 必须是对象")
    basis_doc = _require_text(basis.get("basis_doc"), case_id, "expected_basis.basis_doc")
    basis_no = _require_text(basis.get("basis_no"), case_id, "expected_basis.basis_no")
    basis_clause = _require_text(basis.get("basis_clause"), case_id, "expected_basis.basis_clause")
    quote = _require_text(basis.get("quote"), case_id, "expected_basis.quote")
    if basis_no != BASIS_DOC_NO:
        raise GoldFixtureError(
            f"{case_id}：依据文号应为 {BASIS_DOC_NO}，实际「{basis_no}」"
        )
    if "core_systems_18" not in basis_doc:
        raise GoldFixtureError(
            f"{case_id}：依据文件应指向《医疗质量安全核心制度要点》18 项全文，实际「{basis_doc}」"
        )
    if basis_index is not None:
        if not basis_index.has(basis_clause):
            raise GoldFixtureError(
                f"{case_id}：依据条款号「{basis_clause}」在依据正文中查不到"
            )
        body = basis_index.text_of(basis_clause)
        if body and quote not in body:
            raise GoldFixtureError(
                f"{case_id}：原文摘录未出现在「{basis_clause}」正文中 —— 依据必须能回指原文"
            )

    # --- 输入 -----------------------------------------------------------
    payload = raw.get("input")
    if not isinstance(payload, dict):
        raise GoldFixtureError(f"{case_id}：input 必须是对象")
    records = payload.get("records")
    if not isinstance(records, list) or not records:
        raise GoldFixtureError(f"{case_id}：input.records 必须为非空数组")
    slots = payload.get("duty_slots", [])
    operations = payload.get("operations", [])
    if not isinstance(slots, list) or not isinstance(operations, list):
        raise GoldFixtureError(f"{case_id}：input.duty_slots / input.operations 必须为数组")

    gaps = raw.get("intentional_gaps", [])
    if not isinstance(gaps, list) or any(not isinstance(item, str) for item in gaps):
        raise GoldFixtureError(f"{case_id}：intentional_gaps 必须为字符串数组")
    gap_set = set(gaps)

    _validate_gaps(records, RECORD_FIELDS, gap_set, case_id, "记录")
    _validate_gaps(slots, SLOT_FIELDS, gap_set, case_id, "排班")
    _validate_gaps(operations, OPERATION_FIELDS, gap_set, case_id, "手术")

    record_ids = [str(row.get("record_id", "")) for row in records]
    if len(set(record_ids)) != len(record_ids) and "duplicate_record_id" not in gap_set:
        raise GoldFixtureError(
            f"{case_id}：同一条用例内 record_id 重复 —— 只有冲突场景才允许，"
            f"且须在 intentional_gaps 里声明 duplicate_record_id"
        )

    # --- 期望证据 -------------------------------------------------------
    evidence_raw = raw.get("expected_evidence")
    if not isinstance(evidence_raw, dict):
        raise GoldFixtureError(f"{case_id}：expected_evidence 必须是对象")
    ids = evidence_raw.get("must_include_record_ids", [])
    texts = evidence_raw.get("must_include_text", [])
    if not isinstance(ids, list) or not isinstance(texts, list):
        raise GoldFixtureError(f"{case_id}：expected_evidence 的两个列表字段必须为数组")
    evidence = GoldEvidence(
        must_include_record_ids=tuple(str(item) for item in ids),
        must_include_text=tuple(str(item) for item in texts),
        expect_roster_evidence=bool(evidence_raw.get("expect_roster_evidence", False)),
    )
    unknown = [item for item in evidence.must_include_record_ids if item not in set(record_ids)]
    if unknown:
        raise GoldFixtureError(f"{case_id}：期望证据引用了输入中不存在的记录 {unknown}")
    bodies = [str(row.get("text", "")) for row in records]
    for fragment in evidence.must_include_text:
        if not any(fragment in body for body in bodies):
            raise GoldFixtureError(
                f"{case_id}：期望证据片段「{fragment}」未出现在输入记录正文中"
            )
    if expected_verdict in (VERDICT_PASS, VERDICT_FAIL) and evidence.is_empty:
        raise GoldFixtureError(
            f"{case_id}：确定结论必须给出期望证据（记录 / 原文片段 / 排班行三者至少其一）"
        )

    # --- 标注留痕 -------------------------------------------------------
    source = _require_text(raw.get("annotation_source"), case_id, "annotation_source")
    if source != ANNOTATION_SOURCE:
        raise GoldFixtureError(
            f"{case_id}：annotation_source 必须为 {ANNOTATION_SOURCE}（人工评审），实际「{source}」"
        )
    role = _require_text(raw.get("annotator_role"), case_id, "annotator_role")
    if role not in ANNOTATOR_ROLES:
        raise GoldFixtureError(f"{case_id}：annotator_role「{role}」不在允许角色之内")
    annotated_at = _require_text(raw.get("annotated_at"), case_id, "annotated_at")
    try:
        dt.date.fromisoformat(annotated_at)
    except ValueError as exc:
        raise GoldFixtureError(f"{case_id}：annotated_at 须为 YYYY-MM-DD") from exc
    note = _require_text(raw.get("annotator_note"), case_id, "annotator_note")

    return GoldCase(
        case_id=case_id,
        clause_code=clause_code,
        is_negative=is_negative,
        negative_kind=negative_kind,
        expected_verdict=expected_verdict,
        expected_basis={
            "basis_doc": basis_doc,
            "basis_no": basis_no,
            "basis_clause": basis_clause,
            "quote": quote,
        },
        expected_evidence=evidence,
        input=payload,
        annotation_source=source,
        annotator_role=role,
        annotated_at=annotated_at,
        annotator_note=note,
        naive_verdict=naive_verdict,
        intentional_gaps=tuple(sorted(gap_set)),
        session_id=str(raw.get("session_id", "")),
    )


# ---------------------------------------------------------------------------
# 载入
# ---------------------------------------------------------------------------


def load_gold_cases(
    directory: str | pathlib.Path,
    basis_index: Optional[BasisIndex] = None,
    with_basis: bool = True,
) -> list[GoldCase]:
    """读取并校验 ``tests/gold/cases/*.json`` 下的全部用例。

    校验不通过即抛 :class:`GoldFixtureError` —— 夹具是判定的地基，地基有裂缝时
    宁可直接失败，也不要带着错数据去跑对拍。
    """
    root = pathlib.Path(directory)
    cases_dir = root / "cases"
    if not cases_dir.is_dir():
        raise GoldFixtureError(f"金标准用例目录不存在：{cases_dir}")

    index = basis_index
    if index is None and with_basis:
        index = load_basis_index()

    files = sorted(cases_dir.glob("*.json"))
    if not files:
        raise GoldFixtureError(f"金标准用例目录为空：{cases_dir}")

    collected: list[GoldCase] = []
    seen: dict[str, str] = {}
    for path in files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise GoldFixtureError(f"{path.name}：JSON 解析失败 —— {exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("cases"), list):
            raise GoldFixtureError(f"{path.name}：顶层须为含 cases 数组的对象")
        session_id = str(payload.get("session_id", path.stem))
        for raw in payload["cases"]:
            case = _validate_case(raw, f"{path.name}", index)
            if case.case_id in seen:
                raise GoldFixtureError(
                    f"case_id 重复：{case.case_id}（已见于 {seen[case.case_id]} 与 {path.name}）"
                )
            seen[case.case_id] = path.name
            collected.append(
                dataclasses.replace(case, session_id=session_id)
            )
    return collected


def summarize(cases: Iterable[GoldCase]) -> dict:
    """夹具规模摘要：总数 / 正负样本 / 负样本三类分布 / 病区与期间覆盖。"""
    cases = list(cases)
    negatives = [case for case in cases if case.is_negative]
    by_kind = {kind: 0 for kind in NEGATIVE_KINDS}
    for case in negatives:
        by_kind[case.negative_kind] = by_kind.get(case.negative_kind, 0) + 1
    return {
        "total": len(cases),
        "positives": len(cases) - len(negatives),
        "negatives": len(negatives),
        "negative_ratio": round(len(negatives) / len(cases), 4) if cases else 0.0,
        "negative_kinds": by_kind,
        "wards": sorted({case.ward_code for case in cases if case.ward_code}),
        "periods": sorted({case.period for case in cases if case.period}),
        "clauses": sorted({case.clause_code for case in cases}),
    }
