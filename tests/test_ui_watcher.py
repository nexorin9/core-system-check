# -*- coding: utf-8 -*-
"""任务 48 验收测试：系统托盘常驻 + 投递目录监听 + 定时批次（界面装配 4/6）。

覆盖（task.json id 48 · steps 1–4）：

* 投放文件触发入队：tmp_path 造假 inbox + 真实 csv → 队列与库中出现批次；
* 防抖生效：同一目录短时间内反复触发只入队一次（500ms 防抖 + 内容摘要去重）；
* 重启后续跑：store 里 state=待取数/待判定 的批次，重建 watcher 后重新入队跑完；
* 冻结态批次不重跑（已提交后不得改结论）；
* 托盘菜单四项齐全且徽标可更新（degraded / pending 计数变化断言）；
* offscreen 下真实托盘实例化尽力而为：不可用返回 None，不炸调用方（如实报告）。

Qt 纪律：``QT_QPA_PLATFORM=offscreen`` 在 import PySide6 之前设好。
"""

from __future__ import annotations

import os
import pathlib
import shutil

# 必须在 import PySide6 之前设好（测试不依赖外部环境变量）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from core_system_check.store.repo import (
    STATE_PENDING_CONFIRM,
    STATE_PENDING_FETCH,
    STATE_PENDING_JUDGE,
    STATE_SUBMITTED,
    BatchRepository,
)
from core_system_check.ui import theme
from core_system_check.ui.main_window import MainWindow
from core_system_check.ui.watcher import TRAY_MENU_ITEMS, InboxWatcher, TrayController
from core_system_check.ui.workbench import Workbench
from core_system_check.workflow.errors import WorkflowError

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
SAMPLES_DIR = PROJECT_ROOT / "tests" / "samples"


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
def inbox(tmp_path, workbench):
    """造假投递目录：WARD01/2026-03 放真实种子 csv（记录 + 排班）。"""
    target = workbench.inbox_dir / "WARD01" / "2026-03"
    target.mkdir(parents=True)
    shutil.copyfile(SAMPLES_DIR / "ward_round_export.csv", target / "ward_round_export.csv")
    shutil.copyfile(SAMPLES_DIR / "ward_duty_roster.csv", target / "ward_duty_roster.csv")
    return target


@pytest.fixture
def watcher(workbench):
    w = InboxWatcher(
        workbench,
        debounce_ms=50,
        interval_s=None,  # 测试不依赖轮询定时器，手动 scan_once
        auto_start=False,
    )
    yield w
    w.shutdown()


def wait_idle(qtbot, watcher, timeout_ms: int = 30000) -> None:
    """等待跑批队列排空（worker 线程收尾）。"""
    qtbot.waitUntil(lambda: watcher.is_idle(), timeout=timeout_ms)


# ---------------------------------------------------------------------------
# 任务 48 步骤 1/4：投放文件触发入队 → 队列与库中出现批次
# ---------------------------------------------------------------------------


def test_inbox_file_triggers_batch(qtbot, workbench, watcher, inbox):
    """投递目录出现新文件 → 防抖后入队 → 跑批落库 → 批次进队列。"""
    queued: list[tuple[str, str]] = []
    finished: list[tuple[str, bool, str]] = []
    watcher.batch_queued.connect(lambda ward, period: queued.append((ward, period)))
    watcher.batch_finished.connect(lambda key, ok, msg: finished.append((key, ok, msg)))

    found = watcher.scan_once()
    assert found == [("WARD01", "2026-03")]
    # 防抖窗口（50ms）后入队一次
    qtbot.waitUntil(lambda: queued == [("WARD01", "2026-03")], timeout=5000)

    wait_idle(qtbot, watcher)

    # 库中出现批次且推进到「待科室确认」
    batches = workbench.list_batches()
    assert len(batches) == 1
    record = batches[0]
    assert (record.ward_code, record.period) == ("WARD01", "2026-03")
    assert record.state == STATE_PENDING_CONFIRM
    assert workbench.metrics_for(record.batch_ref).total_rows == 28  # 样例种子数据
    # 完成信号回主线程
    assert finished and finished[0][0] == "WARD01/2026-03" and finished[0][1]

    # 界面队列刷新后出现该批次（选中即满数据判定表）
    window = MainWindow(workbench)
    window.resize(1440, 900)
    window.show()
    qtbot.waitExposed(window)
    assert window.batch_queue.list_widget().count() == 1
    assert window.verdict_panel.model().row_count_total() == 28
    window.close()


def test_scan_idempotent_without_new_files(qtbot, workbench, watcher, inbox):
    """无新文件时重复扫描不入队（内容摘要去重）。"""
    queued: list = []
    watcher.batch_queued.connect(lambda *args: queued.append(args))
    watcher.scan_once()
    wait_idle(qtbot, watcher)
    assert len(queued) == 1
    # 再扫两次（文件未变）→ 快照一致 → 不触发
    assert watcher.scan_once() == []
    assert watcher.scan_once() == []
    qtbot.wait(120)  # 越过防抖窗口
    assert len(queued) == 1


# ---------------------------------------------------------------------------
# 任务 48 步骤 3：防抖——同一目录短时间内反复触发只入队一次
# ---------------------------------------------------------------------------


def test_debounce_collapses_rapid_triggers(qtbot, workbench, watcher, inbox):
    """连续触发 N 次只入队 1 次（500ms 防抖；测试注入 50ms 窗口）。"""
    watcher._debounce_ms = 200  # 放大窗口确保多次触发落在同一窗口内
    queued: list = []
    watcher.batch_queued.connect(lambda *args: queued.append(args))

    key = "WARD01/2026-03"
    for _ in range(5):
        watcher._trigger(key, "WARD01", "2026-03")
    # 窗口内不立即入队
    qtbot.wait(50)
    assert queued == []
    # 窗口结束后只入队一次
    wait_idle(qtbot, watcher)
    assert len(queued) == 1
    assert queued[0] == ("WARD01", "2026-03")
    assert len(workbench.list_batches()) == 1


def test_new_file_after_done_retriggers(qtbot, workbench, watcher, inbox):
    """跑完后投递新文件 → 快照变化 → 再次入队（批次整批替换，不产生第二份）。"""
    watcher.scan_once()
    wait_idle(qtbot, watcher)
    assert len(workbench.list_batches()) == 1
    first_ref = workbench.list_batches()[0].batch_ref

    # 追加一个文件（内容变化）
    extra = inbox / "ward_round_export_part2.csv"
    extra.write_bytes((inbox / "ward_round_export.csv").read_bytes())
    watcher.scan_once()
    wait_idle(qtbot, watcher)
    batches = workbench.list_batches()
    assert len(batches) == 1  # batch_ref 去重：同 (病区, 期间, 规则集) 一份批次
    assert batches[0].batch_ref == first_ref


# ---------------------------------------------------------------------------
# 任务 48 步骤 3：进程重启后未完成批次自动续跑
# ---------------------------------------------------------------------------


def test_restart_resumes_unfinished_batches(qtbot, workbench, inbox):
    """造未完成批次（待判定）→ 重建 watcher（模拟重启）→ 续跑完成。"""
    # 先跑一个真实批次拿到流水线口径的 rule_set_version（续跑批次必须同版本，
    # 否则 batch_ref 不同会另起一份批次）
    report = workbench.run_sample_batch()  # WARD01/2026-03 → 待科室确认
    repo = BatchRepository(workbench.conn)
    # 把状态拨回「待判定」模拟进程中断时的未完成批次
    repo.set_state(report.batch_ref, STATE_PENDING_JUDGE)
    workbench.conn.commit()
    assert repo.get(report.batch_ref).state == STATE_PENDING_JUDGE

    # 第二个批次：待取数（取数未完成；投递目录无 WARD02 文件 → 续跑失败留痕）
    stalled2 = repo.get_or_create(
        "WARD02", "2026-03", report.rule_set_version, state=STATE_PENDING_FETCH
    )
    workbench.conn.commit()

    # 投递目录只有 WARD01 的文件（fixture inbox）
    watcher = InboxWatcher(workbench, debounce_ms=20, interval_s=None, auto_start=False)
    try:
        resumed = watcher.start()  # start() 内部 resume_pending
        assert resumed == 2  # 两个未完成批次都重新入队
        # 等待：WARD01 续跑完成（待判定 → judge_done → 待科室确认）
        # （waitUntil 成功返回 None、超时抛 TimeoutError——不消费返回值）
        qtbot.waitUntil(
            lambda: repo.get(report.batch_ref).state == STATE_PENDING_CONFIRM, timeout=30000
        )
        wait_idle(qtbot, watcher)
        # WARD02 无投递文件 → 跑批失败留痕（错态可重试），库中状态不变
        assert repo.get(stalled2.batch_ref).state == STATE_PENDING_FETCH
    finally:
        watcher.shutdown()


def test_frozen_batch_not_rerun(qtbot, workbench, watcher, inbox):
    """冻结态（已提交）批次：扫描到同目录也不重跑（已提交后不得改结论）。"""
    # 真实跑一批 → 状态机推进到「已提交」（冻结态）
    report = workbench.run_sample_batch()
    from core_system_check.workflow.states import BatchStateMachine

    machine = BatchStateMachine(workbench.conn)
    # run_sample_batch 已推进到「待科室确认」；submit 动作置「已提交」
    machine.advance(report.batch_ref, "submit", actor="ui", detail="测试冻结", commit=False)
    workbench.conn.commit()
    repo = BatchRepository(workbench.conn)
    assert repo.get(report.batch_ref).state == STATE_SUBMITTED

    finished: list = []
    watcher.batch_finished.connect(lambda *args: finished.append(args))
    queued: list = []
    watcher.batch_queued.connect(lambda *args: queued.append(args))
    watcher.scan_once()
    qtbot.wait(150)  # 越过防抖窗口
    assert queued == []  # 冻结态不入队
    assert any("不重跑" in msg for _key, _ok, msg in finished)


# ---------------------------------------------------------------------------
# 任务 48 步骤 2：托盘菜单四项 + 徽标状态可更新
# ---------------------------------------------------------------------------


@pytest.fixture
def tray(workbench, watcher):
    controller = TrayController(workbench, window=None, watcher=watcher)
    return controller


def test_tray_menu_has_four_items(tray):
    """托盘菜单四项齐全：查看主窗口 / 立即跑批 / 打开投递目录 / 退出。"""
    menu = tray.build_menu()
    texts = tray.menu_item_texts(menu)
    assert texts == list(TRAY_MENU_ITEMS)
    assert len(texts) == 4
    # 菜单项带 SVG 图标（非空 QIcon；禁 emoji）
    for action in menu.actions():
        icon = action.icon()
        assert not icon.isNull(), f"菜单项 {action.text()} 缺图标"


def test_tray_badge_state_updates(workbench, tray, watcher):
    """徽标状态可更新：degraded 标记 / 待写回计数 / 批处理中。"""
    # 初始：无批次 → 不降级、待写回 0
    state = tray.badge_state()
    assert state.degraded is False
    assert state.pending_writeback == 0
    assert state.busy is False

    # 落一个降级批（degraded 标记位）→ 徽标降级
    repo = BatchRepository(workbench.conn)
    batch = repo.get_or_create("WARD01", "2026-03", "v1", state=STATE_PENDING_CONFIRM)
    repo.set_flags(batch.batch_ref, degraded=True)
    workbench.conn.commit()
    state = tray.badge_state()
    assert state.degraded is True
    pixmap = tray.render_icon(state)
    assert not pixmap.isNull() and pixmap.width() > 0

    # 待写回计数：置 pending_writeback 标记 → 徽标计数同步
    repo.set_flags(batch.batch_ref, pending_writeback=True)
    workbench.conn.commit()
    state = tray.badge_state()
    assert state.pending_writeback == 1
    assert "待写回 1 批" in state.tooltip
    pixmap = tray.render_icon(state)
    assert not pixmap.isNull()


def test_tray_offscreen_attach_reports_honestly(workbench, tray):
    """offscreen 下真实托盘实例化尽力而为：不可用返回 None，不炸调用方。"""
    available = tray.tray_available()
    attached = tray.attach()
    if not available:
        assert attached is None  # 平台无托盘（offscreen / 无托盘服务）→ 如实返回 None
    else:
        assert attached is not None
        attached.hide()
    # 无论平台是否可用，绘制与菜单逻辑独立可测（上面两条已覆盖）


def test_tray_run_now_enqueues_inbox(qtbot, workbench, tray, watcher, inbox):
    """托盘「立即跑批」：全量扫描入队（去重后）并跑完。"""
    count = watcher.run_now()
    assert count == 1
    wait_idle(qtbot, watcher)
    batches = workbench.list_batches()
    assert len(batches) == 1
    assert batches[0].state == STATE_PENDING_CONFIRM
