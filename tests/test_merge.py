"""任务 31：跨源合并（冲突拒判，不择一）的可复核断言。

覆盖：接口补缺场景正常合并（文件独有记录保留、接口同 record_id 覆盖文件值并留来源）；
同字段冲突场景产出「口径冲突」且不出达标/不达标结论；跨科室代管样本产出「实体冲突」
且不产生达标结论；合并幂等（同输入两次合并结果一致）。

另含**遗留补齐**断言：tests/scale 生成器的 duplicate_record_id 脏形态现在由
``file_drop.read_records`` 对同文件内重复 record_id 的**后出现行**报
E_DUPLICATE_RECORD_ID（带行号，不丢弃首条）。
"""

from __future__ import annotations

import csv
import datetime as dt
import pathlib

import pytest

from core_system_check.adapters.base import DutySlot, ExecutionRecord
from core_system_check.adapters.binding import SynonymEntry, SynonymTable
from core_system_check.engine.merge import (
    COMPARED_FIELDS,
    E_CROSS_WARD_PROXY,
    E_SOURCE_CONFLICT,
    SOURCE_FILE,
    SOURCE_INTERFACE,
    detect_cross_ward_proxy,
    flag_duplicate_record_ids,
    merge_sources,
)
from core_system_check.engine.pipeline import run_records


def _record(record_id: str = "R-1", source_file: str = "api.json", line: int = 2, **over) -> ExecutionRecord:
    base = dict(
        record_id=record_id,
        inpatient_no="IP-1",
        ward_code="WARD01",
        record_type="查房",
        occurred_at=dt.datetime(2026, 3, 2, 8, 30),
        staff_id="10023",
        staff_name="张伟",
        staff_title="主任医师",
        text="查房：评估患者并记录。",
        source_file=source_file,
        source_line=line,
    )
    base.update(over)
    return ExecutionRecord(**base)


# ---------------------------------------------------------------------------
# 接口为准、文件补缺
# ---------------------------------------------------------------------------


def test_merge_interface_wins_file_fills_gaps():
    """接口同 record_id 覆盖文件值并留来源；接口缺的字段由文件补上。"""
    api = _record("R-1", text="")  # 接口侧正文为空
    file_rec = _record("R-1", source_file="drop.csv", line=9, text="查房：文件侧正文。", staff_title="主任医师")
    result = merge_sources([api], [file_rec])
    assert len(result.merged) == 1
    assert not result.conflicts
    merged = result.merged[0]
    # 接口有值的字段以接口为准（来源=接口）
    assert merged.field_sources["record_id"] == SOURCE_INTERFACE
    assert merged.field_sources["occurred_at"] == SOURCE_INTERFACE
    # 接口为空、文件有值 → 文件补缺（来源=文件）
    assert merged.field_sources["text"] == SOURCE_FILE
    assert merged.record.text == "查房：文件侧正文。"
    assert merged.origins == (SOURCE_INTERFACE, SOURCE_FILE)


def test_merge_file_only_record_kept():
    """文件独有的记录保留（接口没有的不丢）。"""
    api = _record("R-1")
    file_rec = _record("R-2", source_file="drop.csv", line=3)
    result = merge_sources([api], [file_rec])
    ids = {item.record_id for item in result.merged}
    assert ids == {"R-1", "R-2"}
    assert not result.conflicts
    for item in result.merged:
        assert item.origins == ((SOURCE_INTERFACE,) if item.record_id == "R-1" else (SOURCE_FILE,))


def test_merge_equal_values_no_conflict():
    """两侧取值一致 → 正常合并（来源记接口，文件路并列）。"""
    api = _record("R-1")
    file_rec = _record("R-1", source_file="drop.csv", line=3)
    result = merge_sources([api], [file_rec])
    assert len(result.merged) == 1
    assert not result.conflicts
    assert result.merged[0].origins == (SOURCE_INTERFACE, SOURCE_FILE)


# ---------------------------------------------------------------------------
# 冲突拒判：不择一、不静默取一边
# ---------------------------------------------------------------------------


def test_merge_conflict_rejected_not_picked():
    """同字段两侧都有值且不同 → 口径冲突进冲突清单，合并产物里没有这条记录。"""
    api = _record("R-1", occurred_at=dt.datetime(2026, 3, 2, 8, 30), text="接口侧正文")
    file_rec = _record("R-1", source_file="drop.csv", line=3, occurred_at=dt.datetime(2026, 3, 2, 20, 30), text="文件侧正文")
    result = merge_sources([api], [file_rec])
    assert result.merged == []
    assert len(result.conflicts) == 1
    conflict = result.conflicts[0]
    assert conflict.record_id == "R-1"
    assert conflict.reason_code == E_SOURCE_CONFLICT
    conflicted_fields = {item.field_name for item in conflict.conflicts}
    assert "occurred_at" in conflicted_fields
    assert "text" in conflicted_fields
    # 每个冲突字段两侧取值都留痕（可核对）。
    for item in conflict.conflicts:
        assert item.left_value != item.right_value


def test_merge_conflict_produces_no_pass_fail_in_pipeline():
    """口径冲突记录走流水线 → 拒判行（待人工），不产生达标/不达标结论。"""
    from core_system_check.clauses.catalog import load_catalog

    clean, conflicts, deduped = flag_duplicate_record_ids(
        [
            _record("R-1", line=2, text="查房：白天版本"),
            _record("R-1", line=9, text="查房：晚上版本（接口回传不一致）"),
        ]
    )
    assert clean == []
    assert deduped == 0
    assert len(conflicts) == 1
    assert conflicts[0].reason_code == E_SOURCE_CONFLICT

    # 流水线：冲突记录被短路，同组因冲突传导也判待人工（不按 0 次判不达标）。
    slot = DutySlot(
        ward_code="WARD01", day=dt.date(2026, 3, 2), staff_id="10023", staff_name="张伟",
        staff_level="高", is_workday=True, shift="白班", source_file="r.csv", source_line=2,
    )
    duplicated = [
        _record("R-1", line=2, text="查房：白天版本"),
        _record("R-1", line=9, text="查房：晚上版本（接口回传不一致）"),
    ]
    result = run_records(duplicated, [slot], catalog=load_catalog())
    reject_rows = [row for row in result.verdict_rows if row.clause_code == "" and row.subject_id == "R-1"]
    assert reject_rows and all(row.verdict == "待人工" for row in reject_rows)
    assert reject_rows[0].reason_code == E_SOURCE_CONFLICT
    # 冲突组传导：CS-R01 对该 (病区, 医师, 日) 判待人工，不出达标/不达标。
    r01 = [row for row in result.verdict_rows if row.clause_code == "CS-R01"]
    assert r01 and all(row.verdict == "待人工" for row in r01)
    assert all(row.reason_code == E_SOURCE_CONFLICT for row in r01)


def test_identical_duplicates_deduped_once():
    """同 record_id 内容完全一致（重复投递）→ 去重计次，不算冲突。"""
    clean, conflicts, deduped = flag_duplicate_record_ids([_record("R-1", line=2), _record("R-1", line=9)])
    assert len(clean) == 1
    assert conflicts == []
    assert deduped == 1


# ---------------------------------------------------------------------------
# 跨科室代管检测
# ---------------------------------------------------------------------------


def _table() -> SynonymTable:
    return SynonymTable(
        [
            SynonymEntry(staff_name="张伟", staff_id="10023", staff_title="主任医师", ward_code="WARD01", source="台账"),
            SynonymEntry(staff_name="陈磊", staff_id="10031", staff_title="主任医师", ward_code="WARD02", source="台账"),
        ]
    )


def test_cross_ward_proxy_detected():
    """记录工号登记在其他病区（同义词表正面证据）→ E_CROSS_WARD_PROXY。"""
    record = _record("R-1", ward_code="WARD02", staff_id="10023", staff_name="张伟")
    slots_w2 = [
        DutySlot(
            ward_code="WARD02", day=dt.date(2026, 3, 10), staff_id="10031", staff_name="陈磊",
            staff_level="高", is_workday=True, shift="白班",
        )
    ]
    assert detect_cross_ward_proxy(record, slots_w2, _table()) == E_CROSS_WARD_PROXY


def test_cross_ward_proxy_via_other_ward_slots():
    """本批排班里该工号出现在其他病区 → 同样判代管。"""
    record = _record("R-1", ward_code="WARD02", staff_id="10023", staff_name="张伟")
    slots = [
        DutySlot(
            ward_code="WARD01", day=dt.date(2026, 3, 10), staff_id="10023", staff_name="张伟",
            staff_level="高", is_workday=True, shift="白班",
        )
    ]
    assert detect_cross_ward_proxy(record, slots, None) == E_CROSS_WARD_PROXY


def test_roster_gap_not_proxy():
    """仅「该日无排班」且工号查无登记 → 不判代管（排班缺口交 E_ROSTER_MISSING 待人工）。"""
    record = _record("R-1", ward_code="WARD01", staff_id="10099", staff_name="陈某某")
    slots = [
        DutySlot(
            ward_code="WARD01", day=dt.date(2026, 3, 2), staff_id="10023", staff_name="张伟",
            staff_level="高", is_workday=True, shift="白班",
        )
    ]
    assert detect_cross_ward_proxy(record, slots, _table()) is None


def test_same_ward_slot_not_proxy():
    """本病区当日有排班 → 不是代管。"""
    record = _record("R-1")
    slots = [
        DutySlot(
            ward_code="WARD01", day=dt.date(2026, 3, 2), staff_id="10023", staff_name="张伟",
            staff_level="高", is_workday=True, shift="白班",
        )
    ]
    assert detect_cross_ward_proxy(record, slots, _table()) is None


def test_cross_ward_proxy_pipeline_no_pass_row():
    """跨科室代管样本走流水线 → 实体冲突拒判，不产生达标结论（金标准 S2-011 同型）。"""
    from core_system_check.clauses.catalog import load_catalog

    record = _record("R-1", ward_code="WARD02", staff_id="10023", staff_name="张伟")
    slot = DutySlot(
        ward_code="WARD02", day=dt.date(2026, 3, 2), staff_id="10031", staff_name="陈磊",
        staff_level="高", is_workday=True, shift="白班", source_file="r.csv", source_line=2,
    )
    result = run_records(
        [record], [slot], catalog=load_catalog(), synonym_table=_table(), ward_code="WARD02", period="2026-03"
    )
    # 代管记录被拒判（实体冲突），且不出现以它为主体的达标行。
    proxy_rows = [row for row in result.verdict_rows if row.subject_id == "R-1"]
    assert proxy_rows and all(row.verdict == "待人工" for row in proxy_rows)
    assert any(row.reason_code == E_CROSS_WARD_PROXY for row in proxy_rows)
    assert not any(row.verdict == "达标" and row.staff_id == "10023" for row in result.verdict_rows)


# ---------------------------------------------------------------------------
# 幂等
# ---------------------------------------------------------------------------


def test_merge_idempotent():
    """同输入两次合并结果一致（纯函数、无漂移）。"""
    api = [_record("R-1", text=""), _record("R-2")]
    file_rec = [_record("R-1", source_file="drop.csv", line=9, text="文件侧"), _record("R-3", source_file="drop.csv", line=4)]
    first = merge_sources(api, file_rec)
    second = merge_sources(api, file_rec)
    assert [item.record_id for item in first.merged] == [item.record_id for item in second.merged]
    assert [item.field_sources for item in first.merged] == [item.field_sources for item in second.merged]
    assert len(first.conflicts) == len(second.conflicts)
    assert first.deduped == second.deduped


# ---------------------------------------------------------------------------
# 遗留补齐：file_drop 同文件重复 record_id → E_DUPLICATE_RECORD_ID
# ---------------------------------------------------------------------------


def test_file_drop_duplicate_record_id_later_row_reported(tmp_path):
    """同文件内重复 record_id：后出现行报 E_DUPLICATE_RECORD_ID（带行号），首条保留。"""
    from core_system_check.adapters.file_drop import read_records

    path = tmp_path / "dup_export.csv"
    rows = [
        ["病区编码", "记录编号", "住院号", "记录类型", "发生时间", "医师工号", "医师姓名", "医师职称", "记录正文"],
        ["WARD01", "RD-001", "IP-1", "查房", "2026-03-02 08:30", "10023", "张伟", "主任医师", "查房：首条"],
        ["WARD01", "RD-002", "IP-2", "查房", "2026-03-02 09:00", "10023", "张伟", "主任医师", "查房：另一条"],
        ["WARD01", "RD-001", "IP-1", "查房", "2026-03-02 20:30", "10023", "张伟", "主任医师", "查房：重复编号后出现行"],
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        csv.writer(handle).writerows(rows)

    parsed = read_records(path)
    # 首条保留、后出现行被隔离进错误清单（不静默丢弃）。
    assert [r.record_id for r in parsed.records] == ["RD-001", "RD-002"]
    dup_errors = [e for e in parsed.errors if e.code == "E_DUPLICATE_RECORD_ID"]
    assert len(dup_errors) == 1
    assert dup_errors[0].line_no == 4  # 后出现行的真实行号
    assert "RD-001" in dup_errors[0].detail
    assert parsed.failed_lines == 1
