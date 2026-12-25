# -*- coding: utf-8 -*-
"""系统托盘常驻 + 投递目录监听 + 定时批次（任务 48）。

:class:`InboxWatcher` —— 投递目录监听（任务 48 步骤 1/3）：

* ``inbox/{ward_code}/{period}/`` 新文件到达 → ``read_inbox`` → ``run_records``
  → 落库 → 入队，**不阻塞界面线程**：跑批走 :class:`BatchJob`（QThread）
  worker 模式，信号回主线程；
* 定时批次：QTimer 按配置间隔对 inbox 全量扫描（缺省 30s，可配）；
* **防抖与去重**：同一目录短时间内反复触发只入队一次（500ms 防抖 +
  batch_ref/内容摘要去重——同目录同内容已跑过且批次未冻结则跳过）；
* **进程重启后续跑**：store 里 state=待取数/待判定 的批次重启后重新入队。

:class:`TrayController` —— 系统托盘（任务 48 步骤 2）：

* 图标显示进度环（批处理中）+ 待写回条数（``writeback.pending_writeback_count``）
  + 降级徽标（degraded 标记 / DemotionSwitch ``all_manual`` 状态）；
* 菜单四项：「查看主窗口 / 立即跑批 / 打开投递目录 / 退出」；
* 托盘图标用 SVG（``theme.icon_pixmap``），禁 emoji。

offscreen 平台下 :class:`QSystemTrayIcon` 可能不可见——测试聚焦控制器逻辑
（菜单项齐全、徽标状态可更新、进度环绘制函数），:meth:`TrayController.attach`
真实托盘实例化尽力而为并如实报告（不可用返回 None，不炸调用方）。
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from core_system_check.ui import theme
from core_system_check.ui.layout import px, tokens
from core_system_check.ui.workbench import (
    BatchJob,
    Workbench,
)
from core_system_check.store.repo import (
    STATE_PENDING_FETCH,
    STATE_PENDING_JUDGE,
    BatchRecord,
    BatchRepository,
)
from core_system_check.workflow.states import VERDICT_FROZEN_STATES

#: 托盘菜单四项（任务 48 步骤 2；顺序即菜单顺序）。
TRAY_MENU_ITEMS: Tuple[str, ...] = ("查看主窗口", "立即跑批", "打开投递目录", "退出")

#: 菜单项 → SVG 图标名（现有 21 图标内；禁 emoji）。
_TRAY_ITEM_ICONS: dict[str, str] = {
    "查看主窗口": "hospital",
    "立即跑批": "run",
    "打开投递目录": "inbox",
    "退出": "fail",
}

#: 重启续跑的批次状态（待取数 / 待判定——未完成批次）。
_RESUME_STATES = (STATE_PENDING_FETCH, STATE_PENDING_JUDGE)


# ---------------------------------------------------------------------------
# 投递目录监听
# ---------------------------------------------------------------------------


class InboxWatcher(QObject):
    """投递目录监听 + 跑批队列（QThread worker，信号回主线程）。

    参数：

    * ``debounce_ms`` —— 同目录触发防抖窗口（缺省 500ms；测试可注入小值）；
    * ``interval_s`` —— 定时全量扫描间隔（缺省 30s；测试可注入 None 关轮询）；
    * ``auto_start`` —— 构造即 start()（桌面入口用；测试手动控制）。

    信号：``batch_queued(ward, period)`` / ``batch_started(ward, period)`` /
    ``batch_finished(key, ok, message)``（key 形如 ``WARD01/2026-03``）/
    ``idle()``（任务队列排空）。
    """

    batch_queued = Signal(str, str)
    batch_started = Signal(str, str)
    batch_finished = Signal(str, bool, str)
    idle = Signal()

    def __init__(
        self,
        workbench: Workbench,
        inbox_dir: str | pathlib.Path | None = None,
        *,
        debounce_ms: int = 500,
        interval_s: Optional[float] = 30.0,
        auto_start: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._workbench = workbench
        self._inbox_dir = pathlib.Path(inbox_dir) if inbox_dir else workbench.inbox_dir
        self._debounce_ms = int(debounce_ms)
        self._interval_s = interval_s
        self._queue: List[Tuple[str, str]] = []
        self._inflight: set[str] = set()
        self._running: Optional[BatchJob] = None
        #: (ward/period) → 完成时内容摘要（文件集合 hash；去重用）。
        self._done_digest: dict[str, str] = {}
        #: (ward/period) → {文件名: (大小, mtime_ns)}（变更检测）。
        self._snapshots: dict[str, dict] = {}
        self._debounce_timers: dict[str, QTimer] = {}
        self._last_failed: Optional[Tuple[str, str]] = None
        self._timer: Optional[QTimer] = None
        if interval_s is not None:
            self._timer = QTimer(self)
            self._timer.setInterval(int(interval_s * 1000))
            self._timer.timeout.connect(self.scan_once)
        if auto_start:
            self.start()

    # -- 生命周期 -------------------------------------------------------------

    @property
    def inbox_dir(self) -> pathlib.Path:
        return self._inbox_dir

    def start(self) -> int:
        """启动监听：定时扫描 + **重启续跑**（未完成批次重新入队）。

        返回续跑入队批次数（测试与桌面入口消费）。
        """
        if self._timer is not None and not self._timer.isActive():
            self._timer.start()
        return self.resume_pending()

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.stop()

    def shutdown(self, wait_ms: int = 5000) -> None:
        """停止监听并等待在跑任务收尾（桌面入口退出路径）。"""
        self.stop()
        for timer in self._debounce_timers.values():
            timer.stop()
        self._debounce_timers.clear()
        if self._running is not None:
            self._running.wait(wait_ms)
            self._running = None

    def is_busy(self) -> bool:
        return (
            bool(self._queue)
            or bool(self._debounce_timers)
            or (self._running is not None and self._running.isRunning())
        )

    def is_idle(self) -> bool:
        return not self._queue and not self.is_busy()

    # -- 扫描与防抖（任务 48 步骤 1/3） ----------------------------------------

    def scan_once(self) -> List[Tuple[str, str]]:
        """全量扫描投递目录：新文件 / 内容变化的目录触发防抖入队。"""
        found: List[Tuple[str, str]] = []
        if not self._inbox_dir.is_dir():
            return found
        for ward_dir in sorted(self._inbox_dir.iterdir()):
            if not ward_dir.is_dir():
                continue
            for period_dir in sorted(ward_dir.iterdir()):
                if not period_dir.is_dir():
                    continue
                key = f"{ward_dir.name}/{period_dir.name}"
                snapshot = self._file_snapshot(period_dir)
                previous = self._snapshots.get(key)
                self._snapshots[key] = snapshot
                if previous is None or snapshot != previous:
                    found.append((ward_dir.name, period_dir.name))
                    self._trigger(key, ward_dir.name, period_dir.name)
        return found

    def _trigger(self, key: str, ward: str, period: str) -> None:
        """防抖：同一目录短时间内反复触发只入队一次（重设计时窗口）。"""
        timer = self._debounce_timers.get(key)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda k=key, w=ward, p=period: self._fire(k, w, p))
            self._debounce_timers[key] = timer
        timer.start(self._debounce_ms)

    def _fire(self, key: str, ward: str, period: str) -> None:
        self._debounce_timers.pop(key, None)
        self._enqueue(ward, period)

    def run_now(self) -> int:
        """立即跑批（托盘菜单）：全量目录入队，返回入队数（去重后）。"""
        count = 0
        if not self._inbox_dir.is_dir():
            return 0
        for ward_dir in sorted(self._inbox_dir.iterdir()):
            if not ward_dir.is_dir():
                continue
            for period_dir in sorted(ward_dir.iterdir()):
                if not period_dir.is_dir():
                    continue
                if self._enqueue(ward_dir.name, period_dir.name):
                    count += 1
        return count

    def retry_last(self) -> bool:
        """重试最近一次失败的目录（错态「重试」接这里，任务 51 步骤 2）。"""
        if self._last_failed is None:
            return False
        ward, period = self._last_failed
        self._last_failed = None
        return self._enqueue(ward, period, force=True)

    # -- 入队 / 去重 / 续跑 ------------------------------------------------------

    def _enqueue(self, ward: str, period: str, *, force: bool = False) -> bool:
        """入队一个批次（batch_ref/内容摘要去重；冻结态批次拒绝重跑）。"""
        key = f"{ward}/{period}"
        if key in self._inflight or key in self._queue:
            return False
        record = self._find_batch(ward, period)
        if record is not None and not force:
            if record.state in VERDICT_FROZEN_STATES:
                self.batch_finished.emit(
                    key, False, f"批次已是「{record.state}」，不重跑（已提交后不得改结论）"
                )
                return False
            digest = self._content_digest(ward, period)
            if self._done_digest.get(key) == digest:
                return False  # 同内容已跑过且无新文件：去重跳过
        self._queue.append((ward, period))
        self.batch_queued.emit(ward, period)
        self._run_next()
        return True

    def resume_pending(self) -> int:
        """进程重启后未完成批次自动续跑（任务 48 步骤 3）。"""
        count = 0
        for record in self._workbench.list_batches():
            if record.state in _RESUME_STATES:
                if self._enqueue(record.ward_code, record.period, force=True):
                    count += 1
        return count

    def _find_batch(self, ward: str, period: str) -> Optional[BatchRecord]:
        """按 (病区, 期间) 找批次（规则集版本以库内为准；多版本取最新 updated）。"""
        candidates = [
            record
            for record in BatchRepository(self._workbench.conn).list_all()
            if record.ward_code == ward and record.period == period
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda item: item.updated_at)

    def _run_next(self) -> None:
        """串行跑批：同一时刻至多一个工作线程任务（信号回主线程）。"""
        if self._running is not None and self._running.isRunning():
            return
        if not self._queue:
            self.idle.emit()
            return
        ward, period = self._queue.pop(0)
        key = f"{ward}/{period}"
        self._inflight.add(key)
        job = BatchJob(self._workbench, "inbox", ward_code=ward, period=period)
        job.succeeded.connect(lambda report, k=key: self._on_job_done(k, True, report.message))
        job.failed.connect(lambda code, detail, k=key: self._on_job_done(k, False, f"{code}：{detail}"))
        job.start()
        self._running = job
        self.batch_started.emit(ward, period)

    def _on_job_done(self, key: str, ok: bool, message: str) -> None:
        self._inflight.discard(key)
        if ok:
            ward, period = key.split("/", 1)
            self._done_digest[key] = self._content_digest(ward, period)
            self._last_failed = None
        else:
            self._last_failed = tuple(key.split("/", 1))  # type: ignore[arg-type]
        self.batch_finished.emit(key, ok, message)
        self._run_next()

    # -- 内容摘要（去重依据；不读文件内容，取文件集合指纹） ---------------------

    @staticmethod
    def _file_snapshot(directory: pathlib.Path) -> dict[str, tuple[int, int]]:
        snapshot: dict[str, tuple[int, int]] = {}
        for path in sorted(directory.iterdir()):
            if path.is_file() and not path.name.startswith("~$"):
                stat = path.stat()
                snapshot[path.name] = (stat.st_size, stat.st_mtime_ns)
        return snapshot

    def _content_digest(self, ward: str, period: str) -> str:
        import hashlib

        snapshot = self._file_snapshot(self._inbox_dir / ward / period)
        material = "|".join(f"{name}:{size}:{mtime}" for name, (size, mtime) in snapshot.items())
        return hashlib.sha256(material.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 系统托盘（任务 48 步骤 2）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TrayBadgeState:
    """托盘徽标状态（测试可独立构造断言）。"""

    busy: bool = False
    pending_writeback: int = 0
    degraded: bool = False
    demotion_mode: str = "normal"

    @property
    def tooltip(self) -> str:
        parts = ["核心制度执行核查系统"]
        if self.busy:
            parts.append("批处理中")
        if self.pending_writeback:
            parts.append(f"待写回 {self.pending_writeback} 批")
        if self.degraded or self.demotion_mode == "all_manual":
            parts.append("降级：语义条款全待人工，不写回")
        return "｜".join(parts)


class TrayController(QObject):
    """系统托盘控制器：菜单四项 + 徽标状态 + 进度环图标绘制。

    绘制与菜单逻辑不依赖平台托盘可用性（offscreen 可测）；
    :meth:`attach` 尽力实例化真实 :class:`QSystemTrayIcon`。
    """

    def __init__(
        self,
        workbench: Workbench,
        *,
        window=None,
        watcher: Optional[InboxWatcher] = None,
        inbox_dir: str | pathlib.Path | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._workbench = workbench
        self._window = window
        self._watcher = watcher
        self._inbox_dir = pathlib.Path(inbox_dir) if inbox_dir else workbench.inbox_dir
        self._tray: Optional[QSystemTrayIcon] = None
        if watcher is not None:
            watcher.batch_started.connect(self._on_busy_changed)
            watcher.batch_finished.connect(self._on_busy_changed)

    # -- 菜单（任务 48 步骤 2：四项齐全） ---------------------------------------

    def build_menu(self, parent=None) -> QMenu:
        menu = QMenu(parent)
        handlers: dict[str, Callable[[], None]] = {
            "查看主窗口": self._show_window,
            "立即跑批": self._run_now,
            "打开投递目录": self._open_inbox,
            "退出": self._quit,
        }
        for name in TRAY_MENU_ITEMS:
            color = tokens()["color.text"]
            icon = QIcon(theme.icon_pixmap(_TRAY_ITEM_ICONS[name], size=px("size.icon"), color=color))
            action = menu.addAction(icon, name)
            action.triggered.connect(handlers[name])
        return menu

    def menu_item_texts(self, menu: QMenu) -> list[str]:
        return [action.text() for action in menu.actions()]

    def _show_window(self) -> None:
        if self._window is not None:
            self._window.show()
            self._window.raise_()
            self._window.activateWindow()

    def _run_now(self) -> None:
        if self._watcher is not None:
            self._watcher.run_now()

    def _open_inbox(self) -> None:
        from PySide6.QtGui import QDesktopServices, QUrl

        self._inbox_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._inbox_dir)))

    def _quit(self) -> None:
        app = QApplication.instance()
        if app is not None:
            app.quit()

    # -- 徽标状态（degraded / pending / busy） -----------------------------------

    def badge_state(self) -> TrayBadgeState:
        """汇总托盘徽标：批处理中 + 待写回条数 + 降级（批次标记 / DemotionSwitch）。"""
        pending = self._workbench.pending_writeback_count()
        degraded = any(record.degraded for record in self._workbench.list_batches())
        demotion_mode = "normal"
        try:
            demotion_mode = self._workbench.demotion_state().semantic_clause_mode
        except Exception:  # noqa: BLE001 - 状态文件损坏不炸托盘
            demotion_mode = "normal"
        busy = self._watcher.is_busy() if self._watcher is not None else False
        return TrayBadgeState(
            busy=busy,
            pending_writeback=pending,
            degraded=degraded or demotion_mode == "all_manual",
            demotion_mode=demotion_mode,
        )

    def _on_busy_changed(self, *_args) -> None:
        self.refresh()

    # -- 进度环图标绘制（SVG 基底 + 令牌色；无裸色值、无 emoji） ------------------

    def render_icon(self, state: TrayBadgeState) -> QPixmap:
        """托盘图标：基底 SVG + 进度环（批处理中）+ 待写回计数 + 降级标记。"""
        tk = tokens()
        size = px("size.icon-lg")  # 20px 档（SVG 线性图标按令牌尺寸渲染）
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # 基底图标（shield：核查/守护语义；描边染正文令牌色）
        base = theme.icon_pixmap("shield", size=size - px("space.1"), color=tk["color.text"])
        painter.drawPixmap(px("space.1") // 2, px("space.1") // 2, base)
        # 进度环（批处理中）：主色弧环，1px hairline 描边例外
        if state.busy:
            margin = px("space.1") // 2
            painter.setPen(QColor(tk["color.primary"]))
            painter.drawArc(
                margin, margin, size - 2 * margin, size - 2 * margin, 0, 270 * 16
            )
        # 待写回计数（右下角；manual 语义色——等人工处置）
        if state.pending_writeback > 0:
            font = painter.font()
            font.setPixelSize(px("font.size-2xs"))
            painter.setFont(font)
            painter.setPen(QColor(tk["color.manual"]))
            painter.drawText(
                size - px("space.5"), size - px("space.5"), px("space.4"), px("space.4"),
                Qt.AlignmentFlag.AlignCenter,
                str(min(state.pending_writeback, 9)),
            )
        # 降级标记（右上角小圆点；manual 语义色 + 文字承载于 tooltip）
        if state.degraded:
            dot = px("space.1") // 2
            painter.setBrush(QColor(tk["color.manual"]))
            painter.setPen(QColor(tk["color.surface"]))
            painter.drawEllipse(size - px("space.4"), dot, dot, dot)
        painter.end()
        return pixmap

    def refresh(self) -> Optional[QPixmap]:
        """按当前徽标状态重绘图标（真实托盘已挂载时同步上去）。"""
        state = self.badge_state()
        pixmap = self.render_icon(state)
        if self._tray is not None:
            self._tray.setIcon(QIcon(pixmap))
            self._tray.setToolTip(state.tooltip)
        return pixmap

    # -- 真实托盘实例化（offscreen 尽力而为） ------------------------------------

    @staticmethod
    def tray_available() -> bool:
        try:
            return bool(QSystemTrayIcon.isSystemTrayAvailable())
        except Exception:  # noqa: BLE001 - 平台不支持托盘查询
            return False

    def attach(self) -> Optional[QSystemTrayIcon]:
        """实例化并显示真实托盘；平台不可用（如 offscreen）返回 None，如实报告。"""
        if not self.tray_available():
            return None
        tray = QSystemTrayIcon(self._tray_icon_pixmap(), self)
        tray.setContextMenu(self.build_menu(self))
        tray.setToolTip(self.badge_state().tooltip)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray
        return tray

    def _tray_icon_pixmap(self) -> QPixmap:
        return self.render_icon(self.badge_state())

    def _on_tray_activated(self, reason) -> None:  # noqa: ANN001 - Qt 枚举
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._show_window()

    @property
    def tray(self) -> Optional[QSystemTrayIcon]:
        return self._tray
