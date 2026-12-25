"""任务 8：五节点判定流水线的可复核断言（含金标准抽样）。

覆盖：五条完整路径各产出含 decision_path 的判定行；实体冲突短路到拒判行
（不进规则节点）；解析节点拒判（缺关键项 / 口径冲突）；语义不可达时汇总仍产出
并带降级标记；语义判定器注入后 CS-R14 出确定结论；批次豁免校验（理由为空拒绝豁免）。

金标准抽样：run_case 喂 S1/S2/S3/S4/S5/S6/S7/S8 用例的 input，结论方向与
expected_verdict 一致（抽样断言；全量对拍归任务 9）。语义条款（S6-001/002）
用注入的桩判定器验证方向 —— 未注入时 CS-R14 按降级口径全待人工（spec §9）。
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib

import pytest

from core_system_check.adapters.base import DutySlot, ExecutionRecord
from core_system_check.clauses.catalog import load_catalog
from core_system_check.engine.calendar import EngineCalendar
from core_system_check.engine.pipeline import (
    NODE_ENTITY,
    NODE_INGEST,
    NODE_RULE,
    NODE_SEMANTIC,
    run_case,
    run_records,
)
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
)

GOLD_DIR = pathlib.Path(__file__).resolve().parent / "gold" / "cases"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def catalog():
    return load_catalog()


def _record(record_id: str = "R-1", day: str = "2026-03-02", time: str = "08:30", staff_id: str = "10023", staff_name: str = "张伟", ward: str = "WARD01", rtype: str = "查房", line: int = 2, **over) -> ExecutionRecord:
    base = dict(
        record_id=record_id,
        inpatient_no="IP-1",
        ward_code=ward,
        record_type=rtype,
        occurred_at=dt.datetime.fromisoformat(f"{day} {time}"),
        staff_id=staff_id,
        staff_name=staff_name,
        staff_title="主任医师",
        text="查房：评估患者并记录生命体征。",
        source_file="round.csv",
        source_line=line,
    )
    base.update(over)
    return ExecutionRecord(**base)


def _slot(day: str = "2026-03-02", staff_id: str = "10023", staff_name: str = "张伟", is_workday: bool = True, level: str = "高") -> DutySlot:
    return DutySlot(
        ward_code="WARD01",
        day=dt.date.fromisoformat(day),
        staff_id=staff_id,
        staff_name=staff_name,
        staff_level=level,
        is_workday=is_workday,
        shift="白班",
        source_file="roster.csv",
        source_line=2,
    )


def _stub_judge(clause, record, context):
    """桩语义判定器：对金标准 S6 的输入形态给出「达标」方向（任务 9 接真实通道）。"""
    return {
        "verdict": VERDICT_PASS,
        "reason_code": "",
        "evidence_span": (record.text or "")[:30],
        "confidence": 0.9,
    }


# ---------------------------------------------------------------------------
# 五节点路径与 decision_path 留痕
# ---------------------------------------------------------------------------


def test_full_path_rows_carry_decision_path(catalog):
    """完整路径：规则行止于「规则」、语义行止于「语义」，均带节点序列与参数留痕。"""
    result = run_records(
        [_record("R-1"), _record("R-2", time="15:20", line=3)],
        [_slot()],
        catalog=catalog,
        ward_code="WARD01",
        period="2026-03",
    )
    rule_rows = [row for row in result.verdict_rows if row.clause_code == "CS-R01"]
    assert rule_rows and rule_rows[0].verdict == VERDICT_PASS
    assert rule_rows[0].decision_path == (NODE_INGEST, NODE_ENTITY, NODE_RULE)
    semantic_rows = [row for row in result.verdict_rows if row.clause_code == "CS-R14"]
    assert semantic_rows and all(row.verdict == VERDICT_PENDING for row in semantic_rows)
    assert all(row.decision_path == (NODE_INGEST, NODE_ENTITY, NODE_SEMANTIC) for row in semantic_rows)
    # 参数留痕：规则集版本与级别映射版本随判定行落库。
    assert rule_rows[0].operator_params["规则集版本"] == result.rule_set_version
    assert result.decision_path_summary.get(NODE_RULE, 0) >= 1
    assert result.decision_path_summary.get(NODE_SEMANTIC) == len(semantic_rows)


def test_summary_node_still_computes_when_semantic_unreachable(catalog):
    """语义节点不可达 → 续跑至汇总：达成率仍产出，批次打降级标记。"""
    result = run_records([_record("R-1"), _record("R-2", time="15:20", line=3)], [_slot()], catalog=catalog)
    assert result.degraded is True
    assert any("CS-R14" in note for note in result.degradation_notes)
    assert "CS-R01" in result.compliance  # 汇总照常
    r14 = result.rows_for_clause("CS-R14")
    assert r14 and all(row.verdict == VERDICT_PENDING and row.reason_code == "E_SEMANTIC_UNAVAILABLE" for row in r14)


def test_semantic_judge_injection_produces_conclusions(catalog):
    """注入语义判定器后 CS-R14 出确定结论（模型结论仍待确认闸，不自动推进状态）。"""
    result = run_records(
        [_record("R-1")], [_slot()], catalog=catalog, semantic_judge=_stub_judge
    )
    assert result.degraded is False
    r14 = result.rows_for_clause("CS-R14")
    assert r14 and r14[0].verdict == VERDICT_PASS
    assert "语义结论依据" in r14[0].operator_params


# ---------------------------------------------------------------------------
# 短路与拒判：实体冲突 / 口径冲突 / 解析拒判
# ---------------------------------------------------------------------------


def test_entity_conflict_short_circuits_to_reject_row(catalog):
    """实体冲突（同名不同工号）的记录不进规则节点，直接产出拒判行。"""
    # 排班台账：张伟 = 10023；记录却写 10026/张伟 → 实体冲突。
    record = _record("R-1", staff_id="10026", staff_name="张伟")
    result = run_records([record], [_slot()], catalog=catalog, ward_code="WARD01", period="2026-03")
    reject_rows = [row for row in result.verdict_rows if row.subject_id == "R-1"]
    assert reject_rows and all(row.verdict == VERDICT_PENDING for row in reject_rows)
    assert reject_rows[0].reason_code == "E_ENTITY_CONFLICT"
    assert reject_rows[0].decision_path == (NODE_INGEST, NODE_ENTITY)  # 止于实体绑定
    # 该记录没有进入规则节点：不存在以它为证据的达标/不达标行。
    for row in result.verdict_rows:
        if row.clause_code:
            assert not any(ev.record_id == "R-1" for ev in row.evidence)


def test_cross_ward_proxy_rejected(catalog):
    """跨科室代管（工号登记在其他病区）→ 实体冲突拒判，不产生达标结论。"""
    from core_system_check.adapters.binding import SynonymEntry, SynonymTable

    table = SynonymTable([SynonymEntry(staff_name="张伟", staff_id="10023", ward_code="WARD01", source="台账")])
    record = _record("R-1", ward="WARD02", staff_id="10023")
    slot = DutySlot(
        ward_code="WARD02", day=dt.date(2026, 3, 2), staff_id="10031", staff_name="陈磊",
        staff_level="高", is_workday=True, shift="白班", source_file="r.csv", source_line=2,
    )
    result = run_records([record], [slot], catalog=catalog, synonym_table=table, ward_code="WARD02", period="2026-03")
    proxy_rows = [row for row in result.verdict_rows if row.subject_id == "R-1"]
    assert proxy_rows and all(row.verdict == VERDICT_PENDING for row in proxy_rows)
    assert any(row.reason_code == "E_CROSS_WARD_PROXY" for row in proxy_rows)


def test_parse_reject_row_for_unattributable_record(catalog):
    """解析节点拒判：缺记录类型的记录落拒判行（待人工），decision_path 止于「解析」。"""
    case_input = {
        "ward_code": "WARD01",
        "period": "2026-04",
        "records": [
            {
                "record_id": "G-1",
                "inpatient_no": "IP-1",
                "ward_code": "WARD01",
                "record_type": "",  # 故意缺失
                "occurred_at": "2026-04-15 09:00",
                "staff_id": "10025",
                "staff_name": "王强",
                "staff_title": "住院医师",
                "text": "记录正文：查房并记录患者体温变化。",
            }
        ],
        "duty_slots": [],
        "operations": [],
    }
    result = run_case(case_input, catalog=catalog)
    reject_rows = [row for row in result.verdict_rows if row.clause_code == "" and row.subject_id == "G-1"]
    assert reject_rows
    assert reject_rows[0].verdict == VERDICT_PENDING
    assert reject_rows[0].reason_code == "E_RECORD_UNATTRIBUTABLE"
    assert reject_rows[0].decision_path == (NODE_INGEST,)
    assert "记录类型" in reject_rows[0].operator_params["拒判原因"]


def test_source_conflict_short_circuits_and_propagates(catalog):
    """口径冲突：同 record_id 内容不一致 → 拒判行 + 该组传导待人工（不择一）。"""
    records = [
        _record("R-1", line=2, text="查房：白天版本"),
        _record("R-1", line=9, text="查房：晚上版本（两侧说法不同）"),
    ]
    result = run_records(records, [_slot()], catalog=catalog, ward_code="WARD01", period="2026-03")
    assert len(result.conflicts) == 1
    reject_rows = [row for row in result.verdict_rows if row.subject_id == "R-1" and row.clause_code == ""]
    assert reject_rows and reject_rows[0].reason_code == "E_SOURCE_CONFLICT"
    r01 = result.rows_for_clause("CS-R01")
    assert r01 and all(row.verdict == VERDICT_PENDING and row.reason_code == "E_SOURCE_CONFLICT" for row in r01)


# ---------------------------------------------------------------------------
# 批次豁免：理由为空不成立（金标准 S6-006），合法豁免单列
# ---------------------------------------------------------------------------


def test_invalid_exemption_rejected_and_judged_normally(catalog):
    """豁免理由为空 → 拒绝豁免、按实际查房次数判定（缺口不能永远查不出来）。"""
    case_input = {
        "ward_code": "WARD01",
        "period": "2026-04",
        "records": [
            {
                "record_id": "G-6",
                "inpatient_no": "IP-1",
                "ward_code": "WARD01",
                "record_type": "查房",
                "occurred_at": "2026-04-14 09:30",
                "staff_id": "10023",
                "staff_name": "张伟",
                "staff_title": "主任医师",
                "text": "查房：查看患者切口并记录引流。",
            }
        ],
        "duty_slots": [
            {"day": "2026-04-14", "staff_id": "10023", "staff_name": "张伟", "staff_level": "高", "is_workday": True, "shift": "白班"}
        ],
        "operations": [],
        "exemption": {"requested": True, "reason": ""},
    }
    result = run_case(case_input, catalog=catalog)
    r01 = result.rows_for_clause("CS-R01")
    assert r01 and r01[0].verdict == VERDICT_FAIL  # 1 次 < 2，不达标（不是本期豁免）
    assert any(code == "E_EXEMPT_MALFORMED" or code == "E_EXEMPT_NO_REASON" for code, _ in result.context.exemption_rejections)


def test_valid_exemption_listed_separately(catalog):
    """合法豁免（带条款码与有信息量理由）→ 该条款行转「本期豁免」，不进达成率分子。"""
    result = run_records(
        [_record("R-1")],
        [_slot()],
        catalog=catalog,
        exemptions=[{"clause_code": "CS-R01", "reason": "本批为质控专项抽查，频次条款整体豁免"}],
        ward_code="WARD01",
        period="2026-03",
    )
    r01 = result.rows_for_clause("CS-R01")
    assert r01 and all(row.verdict == VERDICT_EXEMPT for row in r01)
    stat = result.compliance["CS-R01"]
    assert stat[VERDICT_EXEMPT] >= 1
    assert stat["decided"] == 0  # 豁免不进分母


# ---------------------------------------------------------------------------
# 金标准抽样：run_case 结论方向与 expected_verdict 一致
# ---------------------------------------------------------------------------


def _load_case(case_id: str) -> dict:
    for path in sorted(GOLD_DIR.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        for case in payload["cases"]:
            if case["case_id"] == case_id:
                return case
    raise KeyError(f"金标准用例不存在：{case_id}")


def _subjects(case: dict) -> set[str]:
    ids = {str(r.get("record_id") or "") for r in case["input"].get("records", [])}
    ids |= {str(o.get("operation_no") or "") for o in case["input"].get("operations", [])}
    return ids - {""}


def _case_rows(result, case: dict) -> list:
    """用例判定对象的行：先条款行（带对象回指），再拒判行，最后该条款全部行。"""
    subjects = _subjects(case)
    clause = case["clause_code"]

    def _related(row) -> bool:
        return row.subject_id in subjects or any(ev.record_id in subjects for ev in row.evidence)

    rows = [row for row in result.rows_for_clause(clause) if _related(row)]
    if not rows:
        rows = [row for row in result.verdict_rows if row.clause_code == "" and _related(row)]
    if not rows:
        rows = result.rows_for_clause(clause)
    return rows


GOLD_SAMPLES = [
    # (case_id, expected_verdict, 备注)
    ("GOLD-S1-001", VERDICT_PASS, "工作日 2 次查房达标"),
    ("GOLD-S1-004", VERDICT_FAIL, "工作日 1 次不达标"),
    ("GOLD-S1-005", VERDICT_FAIL, "有排班无查房，证据指排班行"),
    ("GOLD-S1-011", VERDICT_PENDING, "计划性表述待人工（语义）"),
    ("GOLD-S1-013", VERDICT_PENDING, "无排班 E_ROSTER_MISSING"),
    ("GOLD-S1-014", VERDICT_FAIL, "周六补班按排班口径判不达标（naive 达标是要防的错）"),
    ("GOLD-S1-016", VERDICT_PENDING, "未登记工号不计入任何人次数"),
    ("GOLD-S2-004", VERDICT_PASS, "最高级别周 2 次达标"),
    ("GOLD-S2-011", VERDICT_PENDING, "跨科室代管拒判"),
    ("GOLD-S2-013", VERDICT_FAIL, "周频次不得跨周累加"),
    ("GOLD-S3-008", VERDICT_PASS, "跨月自然周达标"),
    ("GOLD-S3-009", VERDICT_FAIL, "周六补班排班口径优先"),
    ("GOLD-S3-011", VERDICT_PENDING, "是否工作日空 → 口径未登记待人工"),
    ("GOLD-S3-012", VERDICT_PENDING, "同编号冲突拒判不择一"),
    ("GOLD-S4-001", VERDICT_PASS, "急会诊 8 分钟达标"),
    ("GOLD-S4-002", VERDICT_FAIL, "急会诊 13 分钟不达标"),
    ("GOLD-S4-005", VERDICT_PASS, "抢救 5h20m 入病历达标"),
    ("GOLD-S4-006", VERDICT_PASS, "跨零点同一场抢救"),
    ("GOLD-S4-008", VERDICT_PASS, "主治及以上 2 人达标"),
    ("GOLD-S4-009", VERDICT_FAIL, "超 10 分钟不达标"),
    ("GOLD-S4-010", VERDICT_FAIL, "超 24 小时不达标"),
    ("GOLD-S4-011", VERDICT_PENDING, "缺分钟精度待人工"),
    ("GOLD-S4-012", VERDICT_FAIL, "超 6 小时不达标"),
    ("GOLD-S4-013", VERDICT_FAIL, "签字人≠主持人不达标"),
    ("GOLD-S4-014", VERDICT_PENDING, "缺签名待人工"),
    ("GOLD-S4-015", VERDICT_PENDING, "缺请求时刻待人工"),
    ("GOLD-S4-016", VERDICT_PENDING, "会诊申请单拒判"),
    ("GOLD-S5-001", VERDICT_PASS, "非急诊有术前讨论且术者参加"),
    ("GOLD-S5-002", VERDICT_PASS, "结论记入病历"),
    ("GOLD-S5-003", VERDICT_PASS, "危急值三要素齐全"),
    ("GOLD-S5-007", VERDICT_EXEMPT, "急诊手术本期豁免"),
    ("GOLD-S5-008", VERDICT_FAIL, "只有表头无结论不达标"),
    ("GOLD-S5-009", VERDICT_FAIL, "只登记未处置不达标"),
    ("GOLD-S5-010", VERDICT_FAIL, "处置人空白不达标"),
    ("GOLD-S5-011", VERDICT_FAIL, "术者未参加不达标"),
    ("GOLD-S5-012", VERDICT_PENDING, "处置时间只到小时待人工"),
    ("GOLD-S6-006", VERDICT_FAIL, "空理由豁免被拒按实判不达标"),
    ("GOLD-S7-002", VERDICT_PENDING, "同名不同工号实体冲突"),
    ("GOLD-S7-003", VERDICT_PENDING, "同编号冲突拒判"),
    ("GOLD-S7-005", VERDICT_FAIL, "跨年周分别统计不达标"),
    ("GOLD-S7-006", VERDICT_PENDING, "缺记录类型待人工"),
    ("GOLD-S7-007", VERDICT_FAIL, "术后 25h 查房超窗不达标"),
    ("GOLD-S7-008", VERDICT_FAIL, "非术者查房不达标"),
    ("GOLD-S7-009", VERDICT_PENDING, "缺抢救结束时间待人工"),
    ("GOLD-S8-001", VERDICT_PENDING, "择日查房安排待人工"),
    ("GOLD-S8-002", VERDICT_FAIL, "缺内容要素不达标"),
    ("GOLD-S8-003", VERDICT_PENDING, "缺完成时刻待人工"),
    ("GOLD-S8-004", VERDICT_FAIL, "主治及以上不足 2 人不达标"),
]


@pytest.mark.parametrize("case_id,expected,note", GOLD_SAMPLES)
def test_gold_case_verdict_direction(case_id: str, expected: str, note: str, catalog):
    """抽样：run_case 喂金标准 input，用例对象的结论方向与 expected_verdict 一致。"""
    case = _load_case(case_id)
    result = run_case(case["input"], catalog=catalog)
    rows = _case_rows(result, case)
    assert rows, f"{case_id} 未产出任何相关判定行（{note}）"
    verdicts = {row.verdict for row in rows}
    assert expected in verdicts, f"{case_id} 期望 {expected}，实际 {sorted(verdicts)}（{note}）"


def test_gold_semantic_cases_with_injected_judge(catalog):
    """S6-001 / S6-002（CS-R14 正样本）：注入桩判定器后结论方向 = 达标。"""
    for case_id in ("GOLD-S6-001", "GOLD-S6-002"):
        case = _load_case(case_id)
        result = run_case(case["input"], catalog=catalog, semantic_judge=_stub_judge)
        rows = _case_rows(result, case)
        assert rows and VERDICT_PASS in {row.verdict for row in rows}, case_id


def test_gold_semantic_cases_degrade_without_judge(catalog):
    """未注入语义通道：S6-001 / S6-002 按降级口径待人工（如实报告，不为好看挑用例）。"""
    for case_id in ("GOLD-S6-001", "GOLD-S6-002"):
        case = _load_case(case_id)
        result = run_case(case["input"], catalog=catalog)
        rows = _case_rows(result, case)
        assert rows and VERDICT_PENDING in {row.verdict for row in rows}, case_id
        assert result.degraded is True
