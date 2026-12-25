"""口径版本化（任务 19 · M-A）测试。

守四条：

1. 改条款目录 / 改 calendar_version / 改 level_mapping_version 三种情形版本均变化；
2. **仅改注释或空白版本不变**（目录哈希对解析后的数据结构做规范化序列化，剥离注释与空白）；
3. 影响检测正确列出受影响历史批次（幂等键随版本变化，台账侧视作新批次）；
4. 版本登记表留痕可查（时间 / 变更项 / 变更前后哈希，写 JSON，路径可注入）。
"""

from __future__ import annotations

import json
import pathlib
import re

import pytest

from core_system_check.clauses.version import (
    HistoricalBatch,
    VersionRegistry,
    catalog_hash,
    compute_rule_set_version,
    detect_affected_batches,
    rerun_alerts,
)

VERSION_RE = re.compile(r"^v1-[0-9a-f]{8}-cal-.+-lvl-.+$")

BASE_YAML = """\
rule_set: v1
clauses:
  - clause_code: CS-R01
    operator: daily_frequency
    threshold: 2
    workday: true
"""


# ---------------------------------------------------------------------------
# 1. 三种口径变更均使版本变化
# ---------------------------------------------------------------------------


def test_version_changes_when_catalog_changes():
    changed = BASE_YAML.replace("threshold: 2", "threshold: 3")
    v_old = compute_rule_set_version(BASE_YAML, "2026-04", "v1")
    v_new = compute_rule_set_version(changed, "2026-04", "v1")
    assert v_old != v_new


def test_version_changes_when_calendar_changes():
    v_old = compute_rule_set_version(BASE_YAML, "2026-04", "v1")
    v_new = compute_rule_set_version(BASE_YAML, "2026-05", "v1")
    assert v_old != v_new
    assert "cal-2026-05" in v_new


def test_version_changes_when_level_mapping_changes():
    v_old = compute_rule_set_version(BASE_YAML, "2026-04", "v1")
    v_new = compute_rule_set_version(BASE_YAML, "2026-04", "v2")
    assert v_old != v_new
    assert "lvl-v2" in v_new


def test_version_is_reproducible():
    a = compute_rule_set_version(BASE_YAML, "2026-04", "v1")
    b = compute_rule_set_version(BASE_YAML, "2026-04", "v1")
    assert a == b
    assert VERSION_RE.match(a), f"版本串形态非法：{a}"


# ---------------------------------------------------------------------------
# 2. 仅改注释或空白版本不变
# ---------------------------------------------------------------------------


def test_version_unchanged_when_only_comments_change():
    commented = (
        "# 这是注释\n"
        + BASE_YAML
        + "\n# 尾部注释\n  # 缩进注释也不影响解析结构\n"
    )
    assert compute_rule_set_version(BASE_YAML, "2026-04", "v1") == compute_rule_set_version(
        commented, "2026-04", "v1"
    )


def test_version_unchanged_when_only_whitespace_changes():
    # 仅 trailing 空格 / 冒号后空格 / 空行 —— 解析结构不变，版本不应变。
    spaced = BASE_YAML.replace("threshold: 2", "threshold:   2")
    spaced = spaced.replace("rule_set: v1", "rule_set: v1   ")
    spaced = spaced.replace("clauses:\n", "clauses:\n\n   \n")
    assert compute_rule_set_version(BASE_YAML, "2026-04", "v1") == compute_rule_set_version(
        spaced, "2026-04", "v1"
    )


def test_catalog_hash_ignores_comments_and_whitespace():
    blank_lines = "\n\n" + BASE_YAML.replace("\n", "\n\n") + "\n"
    assert catalog_hash(BASE_YAML) == catalog_hash(blank_lines)


def test_catalog_hash_changes_on_real_content_change():
    assert catalog_hash(BASE_YAML) != catalog_hash(BASE_YAML.replace("threshold: 2", "threshold: 5"))


def test_version_of_real_product_catalog_is_stable(tmp_path):
    """真实 catalog.yaml：仅加注释不升版本；改阈值升版本。"""
    product_catalog = (
        pathlib.Path(__file__).resolve().parent.parent
        / "src"
        / "core_system_check"
        / "clauses"
        / "catalog.yaml"
    )
    text = product_catalog.read_text(encoding="utf-8")
    v_plain = compute_rule_set_version(text, "2026-04", "v1")
    v_commented = compute_rule_set_version("# 注释\n" + text + "\n# 尾注\n", "2026-04", "v1")
    assert v_plain == v_commented, "仅改注释不应升版本"
    v_changed = compute_rule_set_version(text.replace("threshold: 2", "threshold: 9"), "2026-04", "v1")
    assert v_changed != v_plain, "改阈值应升版本"


# ---------------------------------------------------------------------------
# 3. 版本登记表
# ---------------------------------------------------------------------------


def test_registry_records_initial_and_changes(tmp_path):
    registry = VersionRegistry(tmp_path / "rule_set_versions.json")
    first = registry.record(BASE_YAML, "2026-04", "v1")
    assert first.changed_items == ("initial",)
    assert first.previous_version == ""

    second = registry.record(BASE_YAML.replace("threshold: 2", "threshold: 3"), "2026-04", "v1")
    assert "catalog" in second.changed_items
    assert second.previous_version == first.rule_set_version

    third = registry.record(BASE_YAML.replace("threshold: 2", "threshold: 3"), "2026-05", "v1")
    assert "calendar_version" in third.changed_items
    assert "catalog" not in third.changed_items


def test_registry_does_not_duplicate_when_nothing_changed(tmp_path):
    registry = VersionRegistry(tmp_path / "rule_set_versions.json")
    registry.record(BASE_YAML, "2026-04", "v1")
    before = len(registry.history())
    # 仅改注释 —— 口径未变，不应产生新条目
    registry.record("# 注释\n" + BASE_YAML, "2026-04", "v1")
    assert len(registry.history()) == before


def test_registry_persists_json_with_audit_fields(tmp_path):
    path = tmp_path / "data" / "rule_set_versions.json"
    registry = VersionRegistry(path)
    entry = registry.record(BASE_YAML, "2026-04", "v1")
    assert path.exists(), "登记表应落盘为 JSON 文件"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, list) and len(payload) == 1
    row = payload[0]
    for field in ("recorded_at", "rule_set_version", "catalog_hash", "calendar_version",
                  "level_mapping_version", "changed_items"):
        assert field in row, f"登记条目缺留痕字段 {field}"
    assert row["rule_set_version"] == entry.rule_set_version
    assert row["catalog_hash"] == entry.catalog_hash


def test_registry_latest_and_history(tmp_path):
    registry = VersionRegistry(tmp_path / "reg.json")
    assert registry.latest() is None
    registry.record(BASE_YAML, "2026-04", "v1")
    registry.record(BASE_YAML, "2026-05", "v1")
    history = registry.history()
    assert len(history) == 2
    assert registry.latest().calendar_version == "2026-05"


# ---------------------------------------------------------------------------
# 4. 影响检测（纯函数）
# ---------------------------------------------------------------------------


def test_detect_affected_batches_lists_version_mismatch():
    new_version = "v1-abcdef12-cal-2026-05-lvl-v1"
    batches = [
        HistoricalBatch("B-001", "v1-11111111-cal-2026-04-lvl-v1"),  # 旧 → 受影响
        HistoricalBatch("B-002", new_version),  # 同版本 → 不受影响
        HistoricalBatch("B-003", "v1-22222222-cal-2026-04-lvl-v2"),  # 旧 → 受影响
    ]
    affected = detect_affected_batches(new_version, batches)
    assert [b.batch_ref for b in affected] == ["B-001", "B-003"]


def test_detect_affected_batches_accepts_dicts():
    new_version = "v-NEW"
    batches = [{"batch_ref": "B-001", "rule_set_version": "v-OLD"}, {"batch_ref": "B-002", "rule_set_version": "v-NEW"}]
    affected = detect_affected_batches(new_version, batches)
    assert [b.batch_ref for b in affected] == ["B-001"]


def test_detect_affected_batches_is_idempotent():
    batches = [HistoricalBatch("B-001", "v-OLD"), HistoricalBatch("B-002", "v-CUR")]
    first = detect_affected_batches("v-CUR", batches)
    second = detect_affected_batches("v-CUR", batches)
    assert first == second


def test_rerun_alerts_message_and_fields():
    batches = [HistoricalBatch("B-001", "v-OLD")]
    alerts = rerun_alerts("v-NEW", batches)
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.batch_ref == "B-001"
    assert alert.previous_version == "v-OLD"
    assert alert.new_version == "v-NEW"
    assert "口径已变更，需重跑" in alert.message


def test_rerun_alerts_empty_when_all_current():
    batches = [HistoricalBatch("B-001", "v-CUR")]
    assert rerun_alerts("v-CUR", batches) == []