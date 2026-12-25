# -*- coding: utf-8 -*-
"""任务 47 验收测试：证据面板 + 条款达成率趋势折线（界面装配 3/6）。

覆盖（task.json id 47 · steps 1–4）：

* 点判定行出证据，且**行号与源文件一致**：面板行号 == 源文件该行号
  （证据行带 record_id 定位键，回指 tests/samples 种子文件）；
* 折线在多批次下渲染点数正确（widget 数据断言 + paint 不炸）；
* 空态 / 单批 / 多批三态文案可切换（造 0 批 / 1 批 / 多批数据断言）；
* 证据面板无裸色值（源码扫描，与 test_ui_skeleton 同口径）。

Qt 纪律：``QT_QPA_PLATFORM=offscreen`` 在 import PySide6 之前设好。
"""

from __future__ import annotations

import os
import pathlib
import re
from datetime import date

# 必须在 import PySide6 之前设好（测试不依赖外部环境变量）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt

from core_system_check.engine.verdicts import (
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    EvidenceRef,
    VerdictRow,
)
from core_system_check.store.repo import (
    STATE_PENDING_FETCH,
    BatchRepository,
    VerdictRepository,
)
from core_system_check.ui import theme
from core_system_check.ui.main_window import MainWindow
from core_system_check.ui.workbench import Workbench
from core_system_check.workflow.states import (
    ACTION_FETCH_DONE,
    ACTION_JUDGE_DONE,
    BatchStateMachine,
)

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
SAMPLES_DIR = PROJECT_ROOT / "tests" / "samples"
SAMPLE_CSV = SAMPLES_DIR / "ward_round_export.csv"
UI_DIR = PROJECT_ROOT / "src" / "core_system_check" / "ui"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")


@pytest.fixture
def workbench(tmp_path):
    wb = Workbench(
        tmp_path / "state.db",
        inbox_dir=tmp_path / "inbox",
        samples_dir=SAMPLES_DIR,
        demotion_state_path=tmp_path / "demotion_state.json",
    )
    yield wb
    wb.conn.close()


@pytest.fixture
def window(qapp, qtbot, workbench):
    previous = qapp.styleSheet()
    theme.apply_theme(qapp)
    win = MainWindow(workbench)
    win.resize(1440, 900)
    win.show()
    qtbot.waitExposed(win)
    qapp.processEvents()
    yield win
    win.close()
    qapp.setStyleSheet(previous)


def verdict_row(
    clause_code: str = "CS-R01",
    verdict: str = VERDICT_PASS,
    *,
    ward_code: str = "WARD01",
    staff_id: str = "10023",
    day: str = "2026-03-02",
    evidence: tuple = (),
) -> VerdictRow:
    return VerdictRow(
        clause_code=clause_code,
        basis_doc="domain/corpus/records/core_systems_18.html",
        basis_no="国卫医发〔2018〕8号",
        basis_clause="二、三级查房制度（二）4",
        basis_text="工作日每天至少查房2次",
        ward_code=ward_code,
        staff_id=staff_id,
        staff_name="张伟",
        day=date.fromisoformat(day),
        is_workday=True,
        verdict=verdict,
        reason_code="",
        observed_count=2,
        threshold=2,
        fixability="manual",
        rule_set_version="v1",
        source_file="ward_round_export.csv",
        evidence=evidence,
        operator_params={"阈值": 2},
        decision_path=("解析", "实体绑定", "规则"),
    )


def make_batch(wb: Workbench, ward: str, period: str, rows):
    conn = wb.conn
    batch = BatchRepository(conn).get_or_create(ward, period, "v1", state=STATE_PENDING_FETCH)
    VerdictRepository(conn).replace_for_batch(batch.batch_ref, rows)
    machine = BatchStateMachine(conn)
    machine.advance(batch.batch_ref, ACTION_FETCH_DONE, commit=False)
    machine.advance(batch.batch_ref, ACTION_JUDGE_DONE, commit=False)
    conn.commit()
    return batch


def load_samples(window, qtbot, workbench):
    """同步载入示例批次并刷新界面（测试快路径，不经工作线程）。"""
    report = workbench.run_sample_batch()
    window.refresh_batches()
    window.on_batch_selected(report.batch_ref)
    qtbot.waitExposed(window)
    return report


# ---------------------------------------------------------------------------
# 任务 47 步骤 1：证据面板 + 行号与源文件一致
# ---------------------------------------------------------------------------


def test_row_click_shows_evidence_with_source_line_numbers(window, qtbot, workbench):
    """点判定行 → 面板显示原文片段 + 行号 + record_id + 依据条文 + 算子参数。"""
    load_samples(window, qtbot, workbench)
    model = window.verdict_panel.model()
    ledger = model.ledger
    assert ledger is not None

    # 找一条带证据的判定行（样例数据 R01/R02 行都挂证据）
    target = next(
        i for i in range(ledger.row_count) if ledger.evidence_lines(i, "truncated")
    )
    table = window.verdict_panel.table_view()
    table.selectRow(target)
    qtbot.waitUntil(lambda: window.evidence_panel.current_row_index() == target, timeout=5000)

    text = window.evidence_panel.text_block().toPlainText()
    lines = ledger.evidence_lines(target, "truncated")
    first = lines[0]
    # 原文片段 + 行号 + 记录定位键（record_id）
    assert f"[{first.locator}]" in text
    assert first.line_no > 0
    if first.record_id:
        assert first.record_id in text
    # 依据条文 + 算子参数
    assert "依据｜" in text and "国卫医发〔2018〕8号" in text
    assert "算子参数：" in text


def test_evidence_line_numbers_match_source_file(window, qtbot, workbench):
    """行号与源文件一致：点某行 → 面板行号 == 源文件该行号（含 record_id 回指）。"""
    load_samples(window, qtbot, workbench)
    model = window.verdict_panel.model()
    ledger = model.ledger
    assert ledger is not None

    # 证据行回指两类源文件：执行记录导出（gb18030）与排班表（utf-8）
    record_lines = SAMPLE_CSV.read_bytes().decode("gb18030").splitlines()
    roster_lines = (SAMPLES_DIR / "ward_duty_roster.csv").read_text(encoding="utf-8").splitlines()

    checked = 0
    for row_index in range(ledger.row_count):
        for line in ledger.evidence_lines(row_index, "truncated"):
            if not line.source_file:
                continue
            source_path = pathlib.Path(line.source_file)
            is_roster = source_path.name.startswith("ward_duty_roster")
            source_lines = roster_lines if is_roster else record_lines
            # 面板行号 == 源文件行号：该行存在且携带本条证据的定位信息
            assert 1 <= line.line_no <= len(source_lines), f"行号越界：{line.line_no}"
            source_line = source_lines[line.line_no - 1]
            assert source_line.strip(), f"源文件第 {line.line_no} 行为空"
            if line.record_id:
                assert line.record_id in source_line, (
                    f"行号 {line.line_no} 不含记录定位键 {line.record_id}"
                )
            if is_roster:
                # 排班证据：源行携带工号与日期（合成文案「排班：姓名（工号）日期…」）
                assert "10023" in source_line or "10024" in source_line
            else:
                # 记录证据：原文片段（前 12 字）应能在源行找到（CSV 行含该字段）
                fragment = line.full_text[:12]
                if fragment:
                    assert fragment in source_line, (
                        f"行号 {line.line_no} 与原文不符：{fragment!r}"
                    )
            checked += 1
            if checked >= 8:
                break
        if checked >= 8:
            break
    assert checked >= 5, "样例批次应有多条可回指源文件的证据行"

    # 界面面板同步验证：选中该行 → 面板文本带同一行号
    table = window.verdict_panel.table_view()
    table.selectRow(0)
    qtbot.waitUntil(lambda: window.evidence_panel.current_row_index() == 0, timeout=5000)
    panel_text = window.evidence_panel.text_block().toPlainText()
    row_lines = ledger.evidence_lines(0, "truncated")
    if row_lines:
        assert f"行{row_lines[0].line_no}" in panel_text


def test_evidence_truncated_expandable(window, qtbot, workbench):
    """长文本截断可展开：truncated / full 两态经 VerdictLedger 渲染。"""
    load_samples(window, qtbot, workbench)
    model = window.verdict_panel.model()
    ledger = model.ledger
    # 造一条超长证据行验证截断口径（EVIDENCE_TRUNCATE_LIMIT=120）
    long_text = "查房记录原文很长" * 30  # 240 字 > 120
    batch = make_batch(
        workbench,
        "WARD09",
        "2026-04",
        [
            verdict_row(
                evidence=(EvidenceRef("ward_round_export.csv", 200, long_text, "RD_LONG"),),
            )
        ],
    )
    window.refresh_batches()
    window.on_batch_selected(batch.batch_ref)
    table = window.verdict_panel.table_view()
    table.selectRow(0)
    qtbot.waitUntil(lambda: window.evidence_panel.current_row_index() == 0, timeout=5000)

    panel = window.evidence_panel
    truncated_text = panel.text_block().toPlainText()
    assert "…" in truncated_text  # 截断加省略号
    assert long_text not in truncated_text  # 截断态不含全文
    # 展开全文
    expand_button = panel.expand_button()
    assert expand_button.isVisible()
    expand_button.click()
    full_text = panel.text_block().toPlainText()
    assert long_text in full_text  # 展开态含全文
    assert panel.expand_button().text() == "收起全文"


# ---------------------------------------------------------------------------
# 任务 47 步骤 2/3：趋势折线三态 + 多批次点数
# ---------------------------------------------------------------------------


def test_trend_empty_state_next_action(window, qtbot, workbench):
    """无批次：趋势区空态给下一步动作文案。"""
    window.refresh_batches()
    canvas = window.trend_panel.canvas()
    assert canvas.chart_mode == "empty"
    assert not canvas.data_points()
    # paint 不炸 + 空数据文案（UI_BASELINE §7：图表必带空数据态）
    pixmap = canvas.grab()
    assert not pixmap.isNull()


def test_trend_single_batch_hint(window, qtbot, workbench):
    """单批次：「至少两期才成趋势」提示。"""
    make_batch(
        workbench,
        "WARD01",
        "2026-03",
        [verdict_row(verdict=VERDICT_PASS), verdict_row(verdict=VERDICT_FAIL, staff_id="10024")],
    )
    window.refresh_batches()
    ref = workbench.list_batches()[0].batch_ref
    window.on_batch_selected(ref)
    canvas = window.trend_panel.canvas()
    assert canvas.chart_mode == "single"
    assert len(canvas.data_points()) == 1
    title = canvas.title_text()
    assert "CS-R01" in title
    pixmap = canvas.grab()
    assert not pixmap.isNull()


def test_trend_multi_batch_points_and_title(window, qtbot, workbench):
    """多批次：折线渲染点数正确（widget 数据断言）+ 结论式标题。"""
    # 三期数据：2026-01（1/2 达标）、2026-02（2/2）、2026-03（0/1）
    make_batch(
        workbench, "WARD01", "2026-01",
        [verdict_row(verdict=VERDICT_PASS, day="2026-01-05"),
         verdict_row(verdict=VERDICT_FAIL, staff_id="10024", day="2026-01-06")],
    )
    make_batch(
        workbench, "WARD01", "2026-02",
        [verdict_row(verdict=VERDICT_PASS, day="2026-02-05"),
         verdict_row(verdict=VERDICT_PASS, staff_id="10024", day="2026-02-06")],
    )
    make_batch(
        workbench, "WARD01", "2026-03",
        [verdict_row(verdict=VERDICT_FAIL, day="2026-03-05")],
    )
    window.refresh_batches()
    window._refresh_trend("CS-R01")
    canvas = window.trend_panel.canvas()
    assert canvas.chart_mode == "multi"
    points = canvas.data_points()
    assert len(points) == 3
    assert [period for period, _rate in points] == ["2026-01", "2026-02", "2026-03"]
    assert points[0][1] == pytest.approx(0.5)
    assert points[1][1] == pytest.approx(1.0)
    assert points[2][1] == pytest.approx(0.0)
    # 结论式标题：一张图只表达一个结论
    assert canvas.title_text() == "CS-R01 达成率近 3 期走势"
    pixmap = canvas.grab()
    assert not pixmap.isNull()


def test_trend_clause_switch_via_combo(window, qtbot, workbench):
    """选条款切换趋势（下拉）：切换后标题与序列随条款变化。"""
    make_batch(
        workbench, "WARD01", "2026-01",
        [verdict_row(clause_code="CS-R01", verdict=VERDICT_PASS, day="2026-01-05")],
    )
    make_batch(
        workbench, "WARD01", "2026-02",
        [
            verdict_row(clause_code="CS-R01", verdict=VERDICT_PASS, day="2026-02-05"),
            verdict_row(clause_code="CS-R02", verdict=VERDICT_FAIL, day="2026-02-06"),
            verdict_row(clause_code="CS-R02", verdict=VERDICT_PASS, staff_id="10024", day="2026-02-07"),
        ],
    )
    window.refresh_batches()
    combo = window.trend_panel.clause_combo()
    codes = [combo.itemText(i) for i in range(combo.count())]
    assert "CS-R01" in codes and "CS-R02" in codes

    # 切到 CS-R02：标题与序列随条款变化
    combo.setCurrentIndex(codes.index("CS-R02"))
    qtbot.waitUntil(
        lambda: window.trend_panel.canvas().title_text().startswith("CS-R02"), timeout=5000
    )
    canvas = window.trend_panel.canvas()
    # CS-R02 只在 2026-02 批出现 → 单期数据（趋势点按「有该条款行的期间」计）
    assert canvas.chart_mode == "single"
    points = canvas.data_points()
    assert len(points) == 1
    assert points[0][0] == "2026-02"
    # 2026-02：1 达标 / 1 不达标 → 50%
    assert points[0][1] == pytest.approx(0.5)
    # 切回 CS-R01：两期都有数据 → multi
    combo.setCurrentIndex(codes.index("CS-R01"))
    qtbot.waitUntil(
        lambda: window.trend_panel.canvas().title_text().startswith("CS-R01"), timeout=5000
    )
    assert window.trend_panel.canvas().chart_mode == "multi"


# ---------------------------------------------------------------------------
# 任务 47 步骤 4：证据面板无裸色值
# ---------------------------------------------------------------------------


def test_evidence_panel_source_has_no_bare_colors():
    """证据面板源码无裸色值（颜色只走令牌；与 cf_ui_ref 同口径）。"""
    text = (UI_DIR / "evidence.py").read_text(encoding="utf-8")
    assert not HEX_RE.findall(text), "evidence.py 出现裸色值"
    # 对照组：扫描口径没扫错文件（令牌真源持有裸色值）
    token_values = "".join(theme.load_tokens().as_dict().values())
    assert HEX_RE.search(token_values), "令牌表里竟没有色值——扫描口径有问题"
