"""任务 24：实体绑定——姓名/职称/工号三种写法归一到 staff_id。

覆盖：三种写法归一到同一 staff_id；同名多工号被拒判且产出「实体冲突」；
无映射记录被标「实体未绑定」；批量中单条绑定失败不影响其他记录
（unresolved 与正常列表分离）；同义词表 YAML 带登记来源与生效日期。
"""

from __future__ import annotations

import datetime as dt
import pathlib

import pytest

from core_system_check.adapters.base import ExecutionRecord
from core_system_check.adapters.binding import (
    VIA_NAME,
    VIA_NAME_TITLE,
    VIA_STAFF_ID,
    BindResult,
    SynonymEntry,
    SynonymTable,
    bind_one,
    bind_records,
)
from core_system_check.errors import all_codes, meaning

TABLE_PATH = pathlib.Path(__file__).resolve().parent.parent / "src" / "core_system_check" / "adapters" / "staff_synonyms.yaml"


def _record(staff_id="", staff_name="", staff_title="", record_id="R-1") -> ExecutionRecord:
    return ExecutionRecord(
        record_id=record_id,
        inpatient_no="IP-1",
        ward_code="WARD01",
        record_type="查房",
        occurred_at=dt.datetime(2026, 3, 2, 8, 30),
        staff_id=staff_id,
        staff_name=staff_name,
        staff_title=staff_title,
        text="查房记录",
        source_file="f.csv",
        source_line=2,
    )


@pytest.fixture()
def table() -> SynonymTable:
    return SynonymTable(
        [
            SynonymEntry(staff_name="张伟", staff_title="主任医师", staff_id="10023"),
            SynonymEntry(staff_name="李静", staff_title="主治医师", staff_id="10024"),
            # 同名多工号：王芳 对应两个工号 → 触发实体冲突
            SynonymEntry(staff_name="王芳", staff_title="住院医师", staff_id="10030"),
            SynonymEntry(staff_name="王芳", staff_title="主治医师", staff_id="10031"),
        ]
    )


# ---------------------------------------------------------------------------
# 三种写法归一到同一 staff_id
# ---------------------------------------------------------------------------


def test_three_writings_normalize_to_same_staff_id(table):
    by_name = bind_one(_record(staff_name="张伟"), table)
    by_name_title = bind_one(_record(staff_name="张伟 主任医师"), table)
    by_explicit_title = bind_one(_record(staff_name="张伟", staff_title="主任医师"), table)
    by_staff_id = bind_one(_record(staff_id="10023"), table)

    assert by_name.staff_id == "10023"
    assert by_name_title.staff_id == "10023"
    assert by_explicit_title.staff_id == "10023"
    assert by_staff_id.staff_id == "10023"
    # 匹配途径可区分（绑定证据）
    assert by_name.matched_via == VIA_NAME
    assert by_name_title.matched_via == VIA_NAME_TITLE
    assert by_staff_id.matched_via == VIA_STAFF_ID


def test_combined_name_title_split(table):
    """「张伟 主任医师」混在姓名字段里也能拆出姓名+职称归一。"""
    bound = bind_one(_record(staff_name="张伟 主任医师"), table)
    assert bound.staff_id == "10023"
    assert bound.matched_via == VIA_NAME_TITLE


# ---------------------------------------------------------------------------
# 同名多工号 → 实体冲突（拒判，不择一）
# ---------------------------------------------------------------------------


def test_same_name_multiple_ids_is_conflict(table):
    unresolved = bind_one(_record(staff_name="王芳"), table)
    assert unresolved.reason_code == "E_ENTITY_CONFLICT"
    assert "10030" in unresolved.detail and "10031" in unresolved.detail
    # 拒判：不返回任何单一 staff_id
    assert not hasattr(unresolved, "staff_id")


def test_title_narrows_conflict_to_single_id(table):
    """同名多工号但职称能唯一收窄 → 可判定（不是冲突）。"""
    bound = bind_one(_record(staff_name="王芳", staff_title="住院医师"), table)
    assert bound.staff_id == "10030"
    assert bound.matched_via == VIA_NAME_TITLE


def test_conflict_code_registered_with_chinese_action():
    assert "E_ENTITY_CONFLICT" in all_codes()
    assert "E_ENTITY_UNBOUND" in all_codes()
    assert meaning("E_ENTITY_CONFLICT").strip()


# ---------------------------------------------------------------------------
# 无映射 → 实体未绑定
# ---------------------------------------------------------------------------


def test_unmapped_record_is_unbound(table):
    unresolved = bind_one(_record(staff_name="赵磊"), table)
    assert unresolved.reason_code == "E_ENTITY_UNBOUND"
    assert "赵磊" in unresolved.detail


def test_empty_name_and_id_is_unbound(table):
    unresolved = bind_one(_record(staff_name="", staff_id=""), table)
    assert unresolved.reason_code == "E_ENTITY_UNBOUND"


# ---------------------------------------------------------------------------
# 批量部分失败隔离：unresolved 与正常列表分离
# ---------------------------------------------------------------------------


def test_batch_partial_failure_isolation(table):
    records = [
        _record(staff_name="张伟", record_id="R-1"),
        _record(staff_name="赵磊", record_id="R-2"),  # 无映射 → unresolved
        _record(staff_name="李静", record_id="R-3"),
        _record(staff_name="王芳", record_id="R-4"),  # 冲突 → unresolved
    ]
    result = bind_records(records, table)

    assert isinstance(result, BindResult)
    assert [b.record.record_id for b in result.bound] == ["R-1", "R-3"]
    assert [u.record.record_id for u in result.unresolved] == ["R-2", "R-4"]
    assert [u.reason_code for u in result.unresolved] == ["E_ENTITY_UNBOUND", "E_ENTITY_CONFLICT"]
    # 单条失败不丢整批：绑定成功的照常交付
    assert result.summary()["bound"] == 2
    assert result.pending_manual == 2
    assert result.summary()["conflicts"] == 1
    assert result.summary()["unbound"] == 1


# ---------------------------------------------------------------------------
# 同义词表 YAML：登记来源 + 生效日期；默认表可装载
# ---------------------------------------------------------------------------


def test_default_synonym_yaml_has_source_and_effective_from():
    table = SynonymTable.from_yaml(TABLE_PATH)
    assert len(table.entries) >= 2
    for entry in table.entries:
        assert entry.source.strip(), f"{entry.staff_name} 缺登记来源 source"
        assert entry.effective_from.strip(), f"{entry.staff_name} 缺生效日期 effective_from"


def test_bind_with_default_yaml():
    """用内置脱敏样例表绑定「张伟（示例）」→ 10023。"""
    table = SynonymTable.from_yaml(TABLE_PATH)
    bound = bind_one(_record(staff_name="张伟（示例）"), table)
    assert bound.staff_id == "10023"


def test_entry_requires_non_empty_keys():
    with pytest.raises(ValueError):
        SynonymEntry(staff_name="", staff_id="10023")
    with pytest.raises(ValueError):
        SynonymEntry(staff_name="张伟", staff_id="  ")