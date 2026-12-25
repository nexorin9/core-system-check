"""语义子集对拍回放（任务 39 步骤 2）。

**对拍口径（如实报告）**：

* 严格口径：``tests/gold/cases/`` 中 ``clause_code == CS-R14`` 的金标准用例
  共 **6 例**（S6 批 5 例 + S8 批 1 例），**不足 12 例**；
* 金标准用例没有 ``needs_semantic`` 输入字段，故按任务文本的放宽口径，把
  **S6（语义性质、实体绑定与豁免标注批）与 S8（要素缺项与语义边界标注批）
  两个语义维度批次**的全部用例一并计入（S6 6 例 + S8 4 例 = **10 例**，
  仍 <12）—— 报告中明示该口径与小样本性质；
* 协议替身（``httpx.MockTransport``，**仅测试数据层**）按金标准
  ``expected_verdict`` 构造响应，回放验证的是**通道正确性**
  （输入组装 → 逐条请求 → 响应解析 → schema 校验 → 结论映射），
  **不是模型真实判定能力**；
* 产出语义子集 precision / recall（对 ``expected_verdict`` 的符合率），
  **不与确定性子集门槛混算**。

运行方式::

    PYTHONPATH=src python -m core_system_check.semantics.replay

会在产品目录 ``reports/semantic-replay.md`` 落盘报告。
"""

from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass, field
from typing import Optional

import httpx

from core_system_check.engine.verdicts import VERDICT_FAIL, VERDICT_PASS
from core_system_check.gold.schema import GoldCase, load_gold_cases
from core_system_check.semantics.degrade import SEMANTIC_CLAUSE_CODE
from core_system_check.semantics.gateway import ModelGateway
from core_system_check.semantics.judge import judge_records

PRODUCT_ROOT = pathlib.Path(__file__).resolve().parents[3]
DEFAULT_GOLD_DIR = PRODUCT_ROOT / "tests" / "gold"
DEFAULT_REPORT_PATH = PRODUCT_ROOT / "reports" / "semantic-replay.md"

#: 语义维度批次（标注说明里写明「语义性质 / 语义边界」的会话）。
SEMANTIC_SESSIONS: tuple[str, ...] = ("S6", "S8")

#: 报告必读的小样本声明（缺一条即不合格）。
DISCLAIMERS: tuple[str, ...] = (
    "小样本估计",
    "替身仅验证通道正确性",
    "不是模型真实判定能力",
    "不与确定性子集门槛混算",
)


@dataclass(frozen=True)
class ReplayCaseResult:
    case_id: str
    clause_code: str
    session_id: str
    expected_verdict: str
    got_verdict: Optional[str]
    ok: bool
    error_code: Optional[str]

    @property
    def match(self) -> bool:
        return self.ok and self.got_verdict == self.expected_verdict


@dataclass
class ReplayResult:
    scope_note: str
    strict_count: int
    total: int
    results: list[ReplayCaseResult] = field(default_factory=list)
    precision: Optional[float] = None
    recall: Optional[float] = None
    agreement: Optional[float] = None

    def summarize(self) -> dict:
        return {
            "scope_note": self.scope_note,
            "strict_count": self.strict_count,
            "total": self.total,
            "precision": self.precision,
            "recall": self.recall,
            "agreement": self.agreement,
        }


def select_semantic_cases(cases: list[GoldCase]) -> tuple[list[GoldCase], str, int]:
    """挑语义子集：严格 CS-R14 ≥12 例则只用严格口径，否则放宽到 S6/S8 语义维度批次。"""
    strict = [case for case in cases if case.clause_code == SEMANTIC_CLAUSE_CODE]
    if len(strict) >= 12:
        return strict, f"严格口径：clause_code=CS-R14 共 {len(strict)} 例（≥12）", len(strict)
    broadened: list[GoldCase] = []
    seen: set[str] = set()
    for case in cases:
        if case.session_id in SEMANTIC_SESSIONS and case.case_id not in seen:
            seen.add(case.case_id)
            broadened.append(case)
    note = (
        f"放宽口径：严格 CS-R14 仅 {len(strict)} 例（<12），金标准无 needs_semantic 字段，"
        f"按任务文本把语义维度批次 S6/S8 全部用例计入，共 {len(broadened)} 例（仍 <12，小样本）"
    )
    return broadened, note, len(strict)


def gold_case_to_records(case: GoldCase) -> list[dict]:
    """金标准记录 → 语义通道逐条调用的 record 形态。"""
    records: list[dict] = []
    for row in case.records:
        meta = {
            key: value
            for key, value in row.items()
            if key not in ("text",) and value not in (None, "")
        }
        records.append(
            {
                "record_id": str(row.get("record_id", "")),
                "record_text": str(row.get("text", "")),
                "record_meta": meta,
                "roster_hint": _roster_hint(case, str(row.get("occurred_at", ""))),
            }
        )
    return records


def _roster_hint(case: GoldCase, occurred_at: str) -> Optional[str]:
    day = str(occurred_at).split(" ")[0]
    slots = [
        slot
        for slot in case.duty_slots
        if str(slot.get("day", "")) == day
    ]
    if not slots:
        return None
    return json.dumps(slots, ensure_ascii=False, sort_keys=True)


def build_replay_transport(case: GoldCase) -> httpx.MockTransport:
    """协议替身：按金标准期望结论构造 OpenAI-compatible 响应（仅测试数据层）。"""
    expected = case.expected_verdict
    evidence_fragments = case.expected_evidence.must_include_text
    record_bodies = [str(row.get("text", "")) for row in case.records]

    def handler(request: httpx.Request) -> httpx.Response:
        # 替身从用户消息里认出是哪条记录（逐条调用的证据），再给期望结论。
        body = json.loads(request.content.decode("utf-8"))
        user_text = body["messages"][1]["content"]
        evidence = ""
        for fragment in evidence_fragments:
            if fragment in user_text:
                evidence = fragment
                break
        if not evidence:
            for record_body in record_bodies:
                if record_body and record_body in user_text:
                    evidence = record_body
                    break
        content = json.dumps(
            {
                "verdict": expected,
                "evidence_span": evidence,
                "confidence": 0.92,
                "reason_code": "GOLD_REPLAY",
            },
            ensure_ascii=False,
        )
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-replay-{case.case_id}",
                "model": "replay-model",
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 320, "completion_tokens": 48, "total_tokens": 368},
            },
        )

    return httpx.MockTransport(handler)


def run_replay(gold_dir: Optional[pathlib.Path] = None) -> ReplayResult:
    """回放金标准语义子集，产出 precision / recall（对 expected_verdict 的符合率）。"""
    cases = load_gold_cases(gold_dir or DEFAULT_GOLD_DIR)
    subset, scope_note, strict_count = select_semantic_cases(cases)

    results: list[ReplayCaseResult] = []
    for case in subset:
        clause = {
            "clause_code": case.clause_code,
            # 条款判定定义原文用金标准依据摘录（与目录 clause_text 同源）。
            "clause_text": case.expected_basis["quote"],
        }
        gateway = ModelGateway(
            base_url="https://replay.invalid/v1",
            api_key="replay-test-key",
            model="replay-model",
            transport=build_replay_transport(case),
            backoff_base=0.0,
            sleep=lambda _seconds: None,
        )
        outcomes = judge_records(clause, gold_case_to_records(case), gateway=gateway)
        for outcome in outcomes:
            results.append(
                ReplayCaseResult(
                    case_id=case.case_id,
                    clause_code=case.clause_code,
                    session_id=case.session_id,
                    expected_verdict=case.expected_verdict,
                    got_verdict=outcome.verdict if outcome.ok else None,
                    ok=outcome.ok,
                    error_code=outcome.error_code,
                )
            )

    # precision / recall：确定结论（达标 / 不达标）口径；agreement：全符合率。
    expected_decided = [item for item in results if item.expected_verdict in (VERDICT_PASS, VERDICT_FAIL)]
    got_decided = [item for item in results if item.got_verdict in (VERDICT_PASS, VERDICT_FAIL)]
    true_positive = sum(
        1 for item in results if item.match and item.expected_verdict in (VERDICT_PASS, VERDICT_FAIL)
    )
    precision = (true_positive / len(got_decided)) if got_decided else None
    recall = (true_positive / len(expected_decided)) if expected_decided else None
    agreement = (sum(1 for item in results if item.match) / len(results)) if results else None

    return ReplayResult(
        scope_note=scope_note,
        strict_count=strict_count,
        total=len(results),
        results=results,
        precision=round(precision, 4) if precision is not None else None,
        recall=round(recall, 4) if recall is not None else None,
        agreement=round(agreement, 4) if agreement is not None else None,
    )


def render_report(result: ReplayResult) -> str:
    """渲染 Markdown 报告（含全部小样本声明）。"""
    lines: list[str] = []
    lines.append("# 语义子集对拍报告（CS-R14 语义通道）")
    lines.append("")
    lines.append("## 对拍口径")
    lines.append("")
    lines.append(f"- {result.scope_note}。")
    lines.append(f"- 严格口径（clause_code=CS-R14）用例数：**{result.strict_count}**。")
    lines.append(f"- 本次回放样本数：**{result.total}**（金标准记录逐条回放，一条记录一次请求）。")
    lines.append("")
    lines.append("## 结果")
    lines.append("")
    lines.append("| 指标 | 数值 | 口径 |")
    lines.append("|---|---|---|")
    lines.append(f"| precision | {_fmt(result.precision)} | 确定结论（达标/不达标）中符合期望的比例 |")
    lines.append(f"| recall | {_fmt(result.recall)} | 期望为确定结论的样本中被正确给出的比例 |")
    lines.append(f"| agreement | {_fmt(result.agreement)} | 全部样本对 expected_verdict 的符合率 |")
    lines.append("")
    lines.append("## 逐例明细")
    lines.append("")
    lines.append("| 用例 | 条款 | 批次 | 期望 | 回放结论 | 符合 |")
    lines.append("|---|---|---|---|---|---|")
    for item in result.results:
        lines.append(
            f"| {item.case_id} | {item.clause_code} | {item.session_id} "
            f"| {item.expected_verdict} | {item.got_verdict or ('失败:' + str(item.error_code))} "
            f"| {'是' if item.match else '否'} |"
        )
    lines.append("")
    lines.append("## 声明（必读）")
    lines.append("")
    lines.append("1. 本报告为**小样本估计**：语义子集样本量不足 12 例（见对拍口径），")
    lines.append("   任何数值都不得当作模型能力的稳定估计。")
    lines.append("2. 回放使用本地协议替身（httpx.MockTransport，仅测试数据层）按金标准")
    lines.append("   期望结论构造响应，**替身仅验证通道正确性**（请求组装 → 响应解析 →")
    lines.append("   schema 校验 → 结论映射），**不是模型真实判定能力**。")
    lines.append("3. 语义子集对拍**不与确定性子集门槛混算**：CS-R01–R13 走规则引擎，")
    lines.append("   其金标准对拍由判定内核侧另行报告。")
    lines.append("4. 人工责任边界：模型结论一律待人工确认，不自动写回、不推进批次状态；")
    lines.append("   不输出诊断与治疗建议。")
    lines.append("")
    return "\n".join(lines)


def _fmt(value: Optional[float]) -> str:
    return f"{value:.4f}" if value is not None else "n/a"


def write_report(result: ReplayResult, path: Optional[pathlib.Path] = None) -> pathlib.Path:
    target = pathlib.Path(path) if path is not None else DEFAULT_REPORT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_report(result), encoding="utf-8")
    return target


def main() -> None:
    result = run_replay()
    path = write_report(result)
    print(f"语义子集对拍完成：{result.total} 例，precision={result.precision}，recall={result.recall}")
    print(f"报告已落盘：{path}")


if __name__ == "__main__":
    main()