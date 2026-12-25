"""判定行模型与条款级达成率（任务 32 扩展）。

判定行是整个产品的最小可核对单位：条款号、依据条文、证据行（原文那一行 + 行号）、
算子参数、结论、原因码、可否自动整改、判定路径、规则集版本。它同时是导出底稿的行、
界面的行、审计链的行。

达成率口径固定为 **分母只计「已判定」条款**：达标 ＋ 不达标。
「不可判定（待人工）」与「本期豁免」各自单列，**不进分母** —— 否则会把「没查出来」
算成「查了不达标」。

任务 32 扩展：

* :data:`VERDICT_EXEMPT`（本期豁免）与金标准 / 条款选择器的豁免口径同源
  （``clauses/selectors.py`` 与 ``gold/schema.py`` 用的都是这个取值）；
* 判定行新增 :attr:`VerdictRow.denominator_note`（**分母口径说明随判定行落库** ——
  「分母只计已判定（达标+不达标），待人工与本期豁免单列」，便于事后解释某月为何
  是这个数）、:attr:`VerdictRow.subject_id` / :attr:`VerdictRow.subject_type`
  （该行判的对象：记录编号 / 手术编号 / 聚合组，金标准对拍与冲突清单回指用）；
* :func:`compliance_by_clause` 增加「本期豁免」计数（豁免条目不计分子也不进分母）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Optional

VERDICT_PASS = "达标"
VERDICT_FAIL = "不达标"
VERDICT_PENDING = "待人工"
VERDICT_EXEMPT = "本期豁免"

DECIDED_VERDICTS = (VERDICT_PASS, VERDICT_FAIL)

#: 分母口径说明（随判定行落库 / 导出，见任务 32 步骤 1）。
DENOMINATOR_NOTE = "分母只计已判定（达标+不达标），待人工与本期豁免单列"


@dataclass(frozen=True)
class EvidenceRef:
    """一条证据：源文件 + 行号 + 原文那一行。"""

    source_file: str
    line_no: int
    text: str
    record_id: str = ""


@dataclass(frozen=True)
class VerdictRow:
    """一条判定行。"""

    clause_code: str
    basis_doc: str
    basis_no: str
    basis_clause: str
    basis_text: str
    ward_code: str
    staff_id: str
    staff_name: str
    #: 判定所属自然日；解析拒判行（如缺发生时间）可能归不到日，允许 None。
    day: Optional[date]
    is_workday: Optional[bool]
    verdict: str
    reason_code: str
    observed_count: Optional[int]
    #: 阈值随算子形态而定：频次=整数、时限={amount, unit}、要素=列表、存在性/语义=空。
    threshold: Any
    fixability: str
    rule_set_version: str
    source_file: str
    evidence: tuple[EvidenceRef, ...] = ()
    operator_params: dict = field(default_factory=dict)
    decision_path: tuple[str, ...] = ()
    #: 分母口径说明（缺省即标准口径文案；导出 / 序列化随行走）。
    denominator_note: str = DENOMINATOR_NOTE
    #: 该行判的对象标识：record_id / operation_no / 聚合组键（组级行为空）。
    subject_id: str = ""
    #: 对象种类：record / operation / group。
    subject_type: str = ""

    @property
    def evidence_line_no(self) -> str:
        return ";".join(str(item.line_no) for item in self.evidence)

    @property
    def evidence_text(self) -> str:
        return " | ".join(item.text for item in self.evidence)


def compliance_by_clause(rows: Iterable[VerdictRow]) -> dict[str, dict]:
    """按条款算达成率。

    返回 ``{条款码: {达标数, 不达标数, 待人工数, 本期豁免数, 已判定数, 达成率}}``。
    达成率分母**只含已判定**（达标 ＋ 不达标）；待人工单列，不进分母。

    「本期豁免」同样单列（任务 32 步骤 2）：豁免条目**不计分子也不进分母**，
    与 ``clauses/selectors.compliance_with_exemptions`` 的口径一致。
    """
    buckets: dict[str, dict[str, int]] = {}
    for row in rows:
        bucket = buckets.setdefault(
            row.clause_code,
            {
                VERDICT_PASS: 0,
                VERDICT_FAIL: 0,
                VERDICT_PENDING: 0,
                VERDICT_EXEMPT: 0,
                "decided": 0,
            },
        )
        if row.verdict in DECIDED_VERDICTS:
            bucket[row.verdict] += 1
            bucket["decided"] += 1
        elif row.verdict == VERDICT_PENDING:
            bucket[VERDICT_PENDING] += 1
        elif row.verdict == VERDICT_EXEMPT:
            bucket[VERDICT_EXEMPT] += 1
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
