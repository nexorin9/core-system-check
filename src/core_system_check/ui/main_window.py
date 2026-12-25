# -*- coding: utf-8 -*-
"""主窗口（任务 4 骨架 + 任务 13/47/50/51 真实接线）。

分区（docs/DESIGN.md §5）：

* 顶部数值条：条款 18 / 本批达成率 / 待人工 三块数值 + **全屏唯一 primary
  按钮**「按条款判定」+ 加载进度条（indeterminant，加载态用）+ 降级批徽标；
* 左侧批次队列 240px（``size.sidebar``）——配角；
* 中部逐条款判定表——**一屏一个主角**（stretch 最大）；
* 右侧证据面板——配角；
* 底部趋势区（QPainter 自绘容器）——配角；
* 状态栏 + 分步日志面板（长任务 >10s 分步日志，任务 51 步骤 1）。

接线纪律（任务 13/47/48/50/51）：

* 业务数据一律经 :class:`~core_system_check.ui.workbench.Workbench`（界面只读
  判定行、只写确认动作）；跑批与写回走 QThread 工作线程，**不阻塞界面线程**；
* 顶部三块数值可追溯到真实数据：条款总数 18（《医疗质量安全核心制度要点》
  18 项，国卫医发〔2018〕8号），并在提示中诚实注明「目录可判定条款 14 条
  （CS-R01–R14），CS-R15–R19 为口径/判不了项显式留白」；达成率与待人工数
  从当前批次判定行实算（compliance 口径：分母只计已判定）；
* 确认闸 / 写回：写回前置 ``require_confirmed`` 检查，未确认批次点写回 →
  错态提示「该判定尚未确认」（403 语义）；**界面不绕过确认直接写回**；
* 长任务三档反馈：>400ms 即时骨架、>2s 进度条、>10s 分步日志
  （阈值经 ``job_thresholds_ms`` 可注入，测试用缩放阈值验证机制）；
* 减弱动效开关（菜单「设置」）：``theme.set_reduce_motion`` 四档时长归零，
  状态变化保留（docs/DESIGN.md §6）。

样式纪律：全部样式走 ``theme.qss``；代码里除 ``0`` / ``1px`` / ``100%`` 外无
裸色值、裸字号、裸间距——取值一律经 :mod:`core_system_check.ui.layout` 的
令牌访问器（UI_BASELINE §1）。图标一律 ``assets/icons/{12,16}/`` 的线性 SVG
（``theme.icon_pixmap``），**禁 emoji**。
"""

from __future__ import annotations

import pathlib
import sys
import time
from typing import Optional, Sequence, Tuple

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from core_system_check.ui import theme
from core_system_check.ui.batch_queue import (
    BatchQueuePanel,
    RealBatchItem,
    skeleton_batch_items,
)
from core_system_check.ui.evidence import EvidencePanel, skeleton_evidence_lines
from core_system_check.ui.layout import px
from core_system_check.ui.trend import TrendPanel
from core_system_check.ui.verdict_table import (
    VerdictTablePanel,
    VerdictViewRow,
    skeleton_verdict_rows,
)
from core_system_check.ui.workbench import (
    STATE_BADGE_TOKENS,
    BatchJob,
    BatchRunReport,
    Workbench,
    WritebackJob,
)
from core_system_check.workflow.errors import WorkflowError

#: 条款总数：《医疗质量安全核心制度要点》18 项（国卫医发〔2018〕8号）。
CORE_SYSTEM_CLAUSE_COUNT = 18

#: 条款总数的诚实注明（任务 13 步骤 3：数字可追溯到真实数据）。
CLAUSE_NOTE = (
    "《医疗质量安全核心制度要点》18 项（国卫医发〔2018〕8号）。"
    "目录可判定条款 14 条（CS-R01–R14）；CS-R15–R19 为口径/判不了项，"
    "显式留白（见 spec §4 判定规则表），不伪装成可判定。"
)

#: 长任务三档反馈缺省阈值（毫秒）：>400ms 即时反馈、>2s 进度条、>10s 分步日志。
DEFAULT_JOB_THRESHOLMS_MS = (400, 2000, 10000)


def _metric_card(value_text: str, caption_text: str, parent=None) -> QFrame:
    """顶部数值块：大数值（metric 令牌层级）+ 说明（caption）。"""
    card = QFrame(parent)
    card.setProperty("role", "card")
    layout = QVBoxLayout(card)
    layout.setSpacing(px("space.1"))
    layout.setContentsMargins(px("space.3"), px("space.2"), px("space.3"), px("space.2"))
    value = QLabel(value_text)
    value.setProperty("variant", "metric")
    caption = QLabel(caption_text)
    caption.setProperty("variant", "caption")
    caption.setWordWrap(True)
    layout.addWidget(value)
    layout.addWidget(caption)
    card._value_label = value  # 接线任务用：状态切换时更新数值
    return card


class MainWindow(QMainWindow):
    """主窗口：五分区 + 七态切换 + 唯一 primary 按钮 + 真实数据接线。"""

    def __init__(
        self,
        workbench: Optional[Workbench] = None,
        parent=None,
        *,
        job_thresholds_ms: Tuple[int, int, int] = DEFAULT_JOB_THRESHOLMS_MS,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("核心制度执行核查系统")
        self._workbench = workbench
        self._watcher = None
        self._job: Optional[BatchJob] = None
        self._job_thresholds_ms = tuple(job_thresholds_ms)
        self._job_started = 0.0
        self._job_progress: Optional[Tuple[int, int]] = None
        self._job_log_lines: list[str] = []
        self._last_action: Optional[tuple] = None
        self._current_batch_ref = ""

        central = QWidget(self)
        root = QVBoxLayout(central)
        root.setSpacing(px("space.4"))
        root.setContentsMargins(px("space.4"), px("space.4"), px("space.4"), px("space.4"))

        # -- 顶部：标题 + 三块数值 + 进度条 + 唯一 primary 按钮 --------------
        top_bar = QHBoxLayout()
        top_bar.setSpacing(px("space.4"))

        title_box = QVBoxLayout()
        title_box.setSpacing(px("space.1"))
        title_row = QHBoxLayout()
        title_row.setSpacing(px("space.2"))
        logo = QLabel()
        # 图标只有 12/16 两档（assets/icons/{12,16}），title 用 16 档
        logo.setPixmap(theme.icon_pixmap("hospital", size=px("size.icon")))
        title = QLabel("核心制度执行核查系统")
        title.setProperty("variant", "pageTitle")
        title_row.addWidget(logo)
        title_row.addWidget(title)
        title_box.addLayout(title_row)
        subtitle = QLabel("国卫医发〔2018〕8号 · 18 项核心制度 · 逐条款判定")
        subtitle.setProperty("variant", "muted")
        title_box.addWidget(subtitle)
        top_bar.addLayout(title_box)
        top_bar.addStretch(1)

        # 顶部数值条是独立分区容器（三块数值卡片），便于接线任务整块更新
        self._metrics_bar = QWidget()
        metrics_layout = QHBoxLayout(self._metrics_bar)
        metrics_layout.setSpacing(px("space.2"))
        metrics_layout.setContentsMargins(0, 0, 0, 0)
        self._card_clauses = _metric_card(str(CORE_SYSTEM_CLAUSE_COUNT), "核心制度条款")
        self._card_clauses.setToolTip(CLAUSE_NOTE)
        self._card_rate = _metric_card("--", "本批达成率（分母只计已判定）")
        self._card_pending = _metric_card("--", "待人工条数")
        for card in (self._card_clauses, self._card_rate, self._card_pending):
            metrics_layout.addWidget(card)
        top_bar.addWidget(self._metrics_bar, 0, Qt.AlignmentFlag.AlignVCenter)

        # 降级批徽标（任务 50 步骤 3：降级批在窗口徽标可见；QSS badge 样式）
        self._degraded_badge = QLabel("降级批")
        self._degraded_badge.setProperty("badge", "manual")
        self._degraded_badge.setVisible(False)
        self._degraded_badge.setToolTip(
            "本批为降级批：语义通道未配置，CS-R14 全部待人工；不推进、不写回（spec §9）"
        )
        top_bar.addWidget(self._degraded_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        # 加载进度条：indeterminant（setRange(0, 0)），仅加载态可见
        self._progress = QProgressBar()
        self._progress.setRange(0, 0)
        self._progress.setTextVisible(False)
        self._progress.setMinimumWidth(px("space.10"))
        self._progress.setVisible(False)
        top_bar.addWidget(self._progress, 0, Qt.AlignmentFlag.AlignVCenter)

        # 一屏一个主角：全屏唯一 primary 按钮
        self._primary_button = QPushButton("按条款判定")
        self._primary_button.setProperty("variant", "primary")
        self._primary_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._primary_button.setToolTip(
            "对选中批次（待取数/待判定）或投递目录新批次跑判定流水线"
        )
        primary_icon = QLabel()
        primary_icon.setPixmap(theme.icon_pixmap("run", size=px("size.icon")))
        # 图标与按钮并排：按钮自带文本，图标放按钮左侧（间距走 space.1 令牌）
        primary_box = QHBoxLayout()
        primary_box.setSpacing(px("space.1"))
        primary_box.addWidget(primary_icon)
        primary_box.addWidget(self._primary_button)
        top_bar.addLayout(primary_box)
        root.addLayout(top_bar)

        # -- 中部：批次队列（240px）+ 判定表（主角）+ 证据面板 --------------
        body = QHBoxLayout()
        body.setSpacing(px("space.4"))
        self.batch_queue = BatchQueuePanel(self)
        self.verdict_panel = VerdictTablePanel(self)
        self.evidence_panel = EvidencePanel(self)
        body.addWidget(self.batch_queue, 0)
        body.addWidget(self.verdict_panel, 2)  # 主角：stretch 最大
        body.addWidget(self.evidence_panel, 1)
        root.addLayout(body, 3)

        # -- 底部：趋势区（QPainter 自绘折线） --------------------------------
        self.trend_panel = TrendPanel(self)
        root.addWidget(self.trend_panel, 1)

        # -- 分步日志面板（>10s 长任务可见，任务 51 步骤 1） ------------------
        self._log_panel = QPlainTextEdit()
        self._log_panel.setReadOnly(True)
        self._log_panel.setMaximumHeight(px("space.10"))
        self._log_panel.setVisible(False)
        root.addWidget(self._log_panel)

        self.setCentralWidget(central)

        # -- 菜单：设置（减弱动效）+ 视图（分步日志） -------------------------
        menu_bar = self.menuBar()
        settings_menu = menu_bar.addMenu("设置")
        self._motion_action = settings_menu.addAction("减弱动效")
        self._motion_action.setCheckable(True)
        self._motion_action.setToolTip(
            "prefers-reduced-motion 的 Qt 等价开关：四档动效时长归零，状态变化保留"
        )
        self._motion_action.toggled.connect(self._on_motion_toggled)
        view_menu = menu_bar.addMenu("视图")
        self._log_action = view_menu.addAction("分步日志")
        self._log_action.setCheckable(True)
        self._log_action.setChecked(False)
        self._log_action.toggled.connect(self._log_panel.setVisible)

        # -- 状态栏：最新动作消息 + 待写回计数 --------------------------------
        self._status = QStatusBar(self)
        self.setStatusBar(self._status)
        self._status_label = QLabel("就绪")
        self._status_label.setProperty("variant", "muted")
        self._status.addWidget(self._status_label, 1)
        self._pending_button = QPushButton("待写回：0")
        self._pending_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._pending_button.setToolTip("写回台账失败的批次进待写回队列；点击看清单与原因")
        self._pending_button.clicked.connect(self._on_pending_clicked)
        self._status.addPermanentWidget(self._pending_button)

        # -- 信号接线 ---------------------------------------------------------
        self._primary_button.clicked.connect(self._on_primary_clicked)
        self.batch_queue.batch_selected.connect(self.on_batch_selected)
        self.batch_queue.sample_load_requested.connect(self.load_sample_batch)
        self.verdict_panel.fetch_requested.connect(self._on_fetch_requested)
        self.verdict_panel.retry_requested.connect(self._on_retry_requested)
        self.verdict_panel.sample_load_requested.connect(self.load_sample_batch)
        self.verdict_panel.row_selected.connect(self._on_row_selected)
        self.verdict_panel.confirm_requested.connect(self._on_confirm_requested)
        self.verdict_panel.withdraw_requested.connect(self._on_withdraw_requested)
        self.verdict_panel.withdraw_batch_requested.connect(self._on_withdraw_batch_requested)
        self.verdict_panel.writeback_requested.connect(self._on_writeback_requested)
        self.trend_panel.clause_selected.connect(self._refresh_trend)

        # 骨架占位数据（不接业务逻辑；workbench 注入后被真实数据覆盖）
        self.batch_queue.set_items(skeleton_batch_items())
        self.evidence_panel.set_evidence(skeleton_evidence_lines())
        self.show_empty()

        if self._workbench is not None:
            self.refresh_batches()

    def set_watcher(self, watcher) -> None:
        """接入投递目录监听器（错态「重试」接 watcher 重跑，任务 51 步骤 2）。"""
        self._watcher = watcher

    # -- 分区只读访问（测试与后续接线用） ------------------------------------

    def metric_bar(self) -> QWidget:
        """顶部数值条分区（条款 18 / 达成率 / 待人工 三块卡片）。"""
        return self._metrics_bar

    def progress_bar(self) -> QProgressBar:
        return self._progress

    def primary_button(self) -> QPushButton:
        return self._primary_button

    def status_label(self) -> QLabel:
        return self._status_label

    def degraded_badge(self) -> QLabel:
        return self._degraded_badge

    def log_panel(self) -> QPlainTextEdit:
        return self._log_panel

    def pending_button(self) -> QPushButton:
        return self._pending_button

    def motion_reduce_action(self):
        return self._motion_action

    # -- 七态切换（任务 4 步骤 2 点名的入口） --------------------------------

    def show_loading(self) -> None:
        """加载骨架态：判定表占位行 + 顶部进度条（indeterminant）。"""
        self._progress.setVisible(True)
        self.verdict_panel.show_loading()

    def show_empty(self) -> None:
        """空态：覆盖层文案 + 下一步动作（投递目录 / 从 EMR 取数 / 示例批次）。"""
        self._progress.setVisible(False)
        self.verdict_panel.show_empty()
        self._set_rate_metric("--")
        self._set_pending_metric("--")
        self._degraded_badge.setVisible(False)

    def show_error(self, code: str, reason: str = "") -> None:
        """错态：错误码 + 原因 + 保留上次结果 + 重试（任务 51 步骤 2）。"""
        self._progress.setVisible(False)
        self.verdict_panel.show_error(code, reason)

    def show_data(self, rows: Sequence[VerdictViewRow]) -> None:
        """满数据态：喂判定行（骨架模式；真实模式走 :meth:`show_batch`）。"""
        self._progress.setVisible(False)
        self.verdict_panel.show_data(rows)
        pending = sum(1 for row in rows if row.badge == "manual")
        self._set_pending_metric(str(pending) if rows else "--")

    def show_batch(self, batch_ref: str) -> None:
        """满数据态（真实模式）：加载批次判定行 + 确认状态 + 数值（任务 13）。"""
        if self._workbench is None:
            return
        self._current_batch_ref = batch_ref
        ledger = self._workbench.ledger_for(batch_ref)
        confirm_states = self._workbench.confirmation_states_for(batch_ref, ledger.rows)
        self.verdict_panel.show_ledger(ledger, confirm_states)
        metrics = self._workbench.metrics_for(batch_ref)
        self._set_rate_metric(metrics.rate_text)
        self._set_pending_metric(str(metrics.pending_manual) if metrics.total_rows else "--")
        self._degraded_badge.setVisible(metrics.degraded)
        self.evidence_panel.show_placeholder()
        self._progress.setVisible(False)
        self._refresh_trend()

    def _set_pending_metric(self, value: str) -> None:
        self._card_pending._value_label.setText(value)

    def _set_rate_metric(self, value: str) -> None:
        self._card_rate._value_label.setText(value)

    # -- 批次队列刷新（任务 13 步骤 1） ---------------------------------------

    def refresh_batches(self) -> None:
        """从状态库读批次 → 队列条目（病区/期间/状态/达成率/待人工/标记位）。"""
        if self._workbench is None:
            return
        items: list[RealBatchItem] = []
        for record in self._workbench.list_batches():
            metrics = self._workbench.metrics_for(record.batch_ref)
            items.append(
                RealBatchItem(
                    batch_ref=record.batch_ref,
                    ward_code=record.ward_code,
                    period=record.period,
                    state=record.state,
                    badge=STATE_BADGE_TOKENS.get(record.state, "info"),
                    rate_text=metrics.rate_text,
                    pending_manual=metrics.pending_manual,
                    total_rows=metrics.total_rows,
                    degraded=record.degraded,
                    partial_failure=record.partial_failure,
                    pending_writeback=record.pending_writeback,
                )
            )
        previous = self.batch_queue.selected_batch_ref()
        self.batch_queue.set_real_items(items)
        if not items:
            self.batch_queue.show_empty()
            self.show_empty()
            self._refresh_trend()
            return
        target = previous if previous in {item.batch_ref for item in items} else items[0].batch_ref
        self.batch_queue.select_batch(target)
        self.on_batch_selected(target)
        self._refresh_pending_count()

    def on_batch_selected(self, batch_ref: str) -> None:
        """选中批次 → 判定表与顶部数值即时切换（任务 13 步骤 1）。"""
        if not batch_ref or self._workbench is None:
            return
        self.show_batch(batch_ref)
        metrics = self._workbench.metrics_for(batch_ref)
        self._set_status(
            f"批次 {metrics.batch_ref[:12]}…：{metrics.total_rows} 行判定 · "
            f"达成率 {metrics.rate_text} · 待人工 {metrics.pending_manual} · {metrics.state}"
        )

    def _on_row_selected(self, row_index: int) -> None:
        """点判定行 → 证据面板（任务 47 步骤 1：行号回指源文件）。"""
        if self._workbench is None or not self._current_batch_ref:
            return
        ledger = self.verdict_panel.model().ledger
        if ledger is None:
            return
        self.evidence_panel.show_verdict(ledger, row_index)

    def _refresh_current_batch(self) -> None:
        if self._current_batch_ref:
            self.show_batch(self._current_batch_ref)

    # -- 趋势（任务 47 步骤 2/3） ---------------------------------------------

    def _refresh_trend(self, clause_code: str = "") -> None:
        if self._workbench is None:
            self.trend_panel.show_empty()
            return
        codes = self._workbench.trend_clause_codes()
        self.trend_panel.set_clauses(codes, selected=clause_code or self.trend_panel.current_clause())
        current = clause_code or self.trend_panel.current_clause()
        if not current:
            self.trend_panel.show_empty()
            return
        self.trend_panel.show_chart(current, self._workbench.trend_series(current))

    # -- 跑批（主按钮 / 示例批次 / 空态动作；任务 13 步骤 4、51 步骤 1） -------

    def load_sample_batch(self) -> None:
        """载入示例批次：tests/samples 种子数据 → 满数据判定表（首屏有数据）。"""
        if self._workbench is None:
            self._set_status("未接状态库——请用桌面入口 python -m core_system_check.ui")
            return
        self._last_action = ("sample",)
        job = BatchJob(self._workbench, "sample", parent=self)
        self._begin_feedback(job, on_success=self._on_batch_done, on_failure=self._on_batch_failed)
        job.start()

    def _on_primary_clicked(self) -> None:
        """「按条款判定」：选中批次续跑或投递目录新批次跑批。"""
        if self._workbench is None:
            self._set_status("未接状态库——请用桌面入口 python -m core_system_check.ui")
            return
        ref = self.batch_queue.selected_batch_ref()
        if ref:
            record = self._workbench.get_batch(ref)
            if record is not None and record.state in ("待取数", "待判定"):
                self._run_inbox_job(record.ward_code, record.period)
                return
        targets = self._find_inbox_targets()
        if targets:
            ward, period = targets[0]
            self._run_inbox_job(ward, period)
            return
        self._set_status(
            "投递目录没有可跑的批次——把导出放进 inbox/{病区}/{期间}/，或点『载入示例批次』"
        )

    def _run_inbox_job(self, ward_code: str, period: str) -> None:
        self._last_action = ("inbox", ward_code, period)
        job = BatchJob(self._workbench, "inbox", ward_code=ward_code, period=period, parent=self)
        self._begin_feedback(job, on_success=self._on_batch_done, on_failure=self._on_batch_failed)
        job.start()

    def _find_inbox_targets(self) -> list[tuple[str, str]]:
        """投递目录下 (病区, 期间)：无批次或批次未冻结的目录才入跑批目标。"""
        inbox = self._workbench.inbox_dir if self._workbench else None
        if inbox is None or not pathlib.Path(inbox).is_dir():
            return []
        existing = {
            (record.ward_code, record.period): record
            for record in self._workbench.list_batches()
        }
        targets: list[tuple[str, str]] = []
        for ward_dir in sorted(pathlib.Path(inbox).iterdir()):
            if not ward_dir.is_dir():
                continue
            for period_dir in sorted(ward_dir.iterdir()):
                if not period_dir.is_dir():
                    continue
                record = existing.get((ward_dir.name, period_dir.name))
                if record is not None and record.state in ("已提交", "整改中", "已闭环"):
                    continue  # 冻结态不重跑（已提交后不得改结论）
                targets.append((ward_dir.name, period_dir.name))
        return targets

    def _on_batch_done(self, report: BatchRunReport) -> None:
        self.refresh_batches()
        self.batch_queue.select_batch(report.batch_ref)
        self.on_batch_selected(report.batch_ref)
        self._set_status(report.message)

    def _on_batch_failed(self, code: str, detail: str) -> None:
        self._progress.setVisible(False)
        self.show_error(code, detail)
        self._set_status(f"跑批失败：{code}——{detail}")

    def _on_fetch_requested(self) -> None:
        """空态「从 EMR 取数」：凭据位未配置时诚实报错，不假装有数据。"""
        from core_system_check import config

        missing = [
            name
            for name in ("EMR_BASE_URL", "EMR_API_TOKEN")
            if config.get_env(name) is None
        ]
        if missing:
            self.show_error(
                # docs/DESIGN.md §4 错态示例口径：401 = 凭据位未配或令牌失效
                "E_HTTP_401",
                "EMR 凭据位未配置（" + "、".join(missing) + "）——可先投递文件到 inbox 或载入示例批次",
            )
            self._set_status("从 EMR 取数被拒：凭据位未配置（不发任何请求）")
            return
        # 凭据位已配置：走投递目录取数同一路径（EMR 出站适配属并行任务面）
        targets = self._find_inbox_targets() if self._workbench else []
        if targets:
            ward, period = targets[0]
            self._run_inbox_job(ward, period)
        else:
            self._set_status("EMR 凭据位已配置，但投递目录无新批次——等待取数任务落地或投递文件")

    def _on_retry_requested(self) -> None:
        """错态「重试」：接 watcher 重跑 / 重发上一次被拒动作（任务 51 步骤 2）。"""
        if self._watcher is not None:
            self._watcher.retry_last()
        action = self._last_action
        if action is None:
            self._set_status("没有可重试的动作——先跑一个批次")
            return
        if action[0] == "writeback":
            self._run_writeback(action[1])
        elif action[0] == "sample":
            self.load_sample_batch()
        elif action[0] == "inbox":
            self._run_inbox_job(action[1], action[2])

    # -- 确认闸（任务 50 步骤 1） ----------------------------------------------

    def _selected_rows(self):
        ref = self.batch_queue.selected_batch_ref()
        if not ref or self._workbench is None:
            return None, []
        rows = self._workbench.verdict_rows(ref)
        indexes = self.verdict_panel.selected_ledger_rows()
        return ref, [rows[i] for i in indexes if i < len(rows)]

    def _on_confirm_requested(self) -> None:
        """逐条确认 / 批量确认（选中行）：走 workflow/confirm.py，留审计。"""
        ref, rows = self._selected_rows()
        if ref is None:
            self._set_status("请先在批次队列选中批次")
            return
        if not rows:
            self._set_status("请先选中判定行（单行=逐条确认，多行=批量确认）")
            return
        try:
            records = self._workbench.confirm_rows(ref, rows)
        except WorkflowError as exc:
            self._show_action_error(exc)
            return
        self._last_action = ("confirm", ref)
        self._refresh_current_batch()
        self._set_status(f"已确认 {len(records)} 行（审计留痕）：批次 {ref[:12]}…")

    def _on_withdraw_requested(self) -> None:
        """逐条撤回：删当前确认 + 留审计（无确认记录 → 提示，不默默接受）。"""
        ref, rows = self._selected_rows()
        if ref is None or not rows:
            self._set_status("请先选中要撤回确认的判定行")
            return
        withdrawn = 0
        try:
            for row in rows:
                self._workbench.withdraw_row(ref, row)
                withdrawn += 1
        except WorkflowError as exc:
            self._show_action_error(exc)
            return
        self._refresh_current_batch()
        self._set_status(f"已撤回 {withdrawn} 行确认（审计留痕）")

    def _on_withdraw_batch_requested(self) -> None:
        """批次级撤回：撤掉全部确认 + 回到「待判定」（留审计）。"""
        ref = self.batch_queue.selected_batch_ref()
        if not ref or self._workbench is None:
            self._set_status("请先选中批次")
            return
        try:
            record = self._workbench.withdraw_batch(ref)
        except WorkflowError as exc:
            self._show_action_error(exc)
            return
        self.refresh_batches()
        self._set_status(f"批次已整批撤回，回到「{record.state}」（审计留痕）")

    def _show_action_error(self, exc: WorkflowError) -> None:
        """动作错态：错误码 + 原因 + 重试（确认闸拒发等，403 语义提示）。"""
        self.verdict_panel.show_action_error(exc.code, exc.detail or "")
        self._set_status(f"{exc.code}——{exc.detail}")

    # -- 写回（任务 50 步骤 2） ------------------------------------------------

    def _on_writeback_requested(self) -> None:
        """写回质控台账：前置 require_confirmed；未确认 → 「该判定尚未确认」。"""
        ref = self.batch_queue.selected_batch_ref()
        if not ref or self._workbench is None:
            self._set_status("请先在批次队列选中批次")
            return
        self._run_writeback(ref)

    def _run_writeback(self, ref: str) -> None:
        try:
            self._workbench.check_confirmed(ref)
        except WorkflowError as exc:
            self._last_action = ("writeback", ref)
            self._show_action_error(exc)  # 403 语义：该判定尚未确认 / 快照失效 / 降级批拦截
            return
        self._last_action = ("writeback", ref)
        job = WritebackJob(self._workbench, ref, parent=self)
        self._begin_feedback(job, on_success=self._on_writeback_done, on_failure=self._on_writeback_failed, skeleton=False)
        job.start()

    def _on_writeback_done(self, outcome) -> None:
        self._progress.setVisible(False)
        if outcome.ok:
            duplicate = "（409 幂等命中：台账已存在同批次，返回首次结果）" if outcome.duplicate else ""
            self._set_status(f"写回成功{duplicate}：批次 {outcome.batch_ref[:12]}…")
        else:
            self._set_status(f"写回失败：{outcome.error_code}——{outcome.detail}")
        self.refresh_batches()
        self._refresh_pending_count()

    def _on_writeback_failed(self, code: str, detail: str) -> None:
        self._progress.setVisible(False)
        self._set_status(f"写回被拒：{code}——{detail}")
        self._refresh_pending_count()
        try:
            from core_system_check import errors as error_registry

            action_text = error_registry.action(code)
            if action_text:
                self._set_status(f"写回被拒：{code}——{detail}。处置：{action_text}")
        except KeyError:
            pass

    # -- 待写回可见（任务 50 步骤 2） -------------------------------------------

    def _refresh_pending_count(self) -> None:
        count = self._workbench.pending_writeback_count() if self._workbench else 0
        self._pending_button.setText(f"待写回：{count}")

    def pending_writeback_menu(self) -> QMenu:
        """待写回清单菜单：批次 + 错误码 + 中文处置提示（测试直接消费）。"""
        menu = QMenu(self)
        items = self._workbench.pending_writeback_batches() if self._workbench else []
        if not items:
            action = menu.addAction("没有待写回批次")
            action.setEnabled(False)
        else:
            for item in items:
                hint = item["action"] or item["detail"]
                menu.addAction(
                    f"{item['ward_code']} {item['period']}｜{item['error_code']}｜{hint}"
                )
        return menu

    def _on_pending_clicked(self) -> None:
        menu = self.pending_writeback_menu()
        menu.exec(self._pending_button.mapToGlobal(self._pending_button.rect().bottomLeft()))

    # -- 长任务三档反馈（任务 51 步骤 1） ---------------------------------------

    def _begin_feedback(self, job, *, on_success, on_failure, skeleton: bool = True) -> None:
        self._job = job
        self._job_started = time.monotonic()
        self._job_progress = None
        self._job_log_lines = []
        job.progress.connect(self._on_job_progress)
        job.log.connect(self._on_job_log)
        job.succeeded.connect(lambda result: self._end_feedback(on_success, result))
        job.failed.connect(
            lambda code, detail: self._end_feedback_args(on_failure, code, detail)
        )
        thresholds = self._job_thresholds_ms
        QTimer.singleShot(thresholds[0], lambda: self._feedback_tick(skeleton))
        QTimer.singleShot(thresholds[1], self._feedback_progress_tick)
        QTimer.singleShot(thresholds[2], self._feedback_log_tick)

    def _job_running(self) -> bool:
        return self._job is not None and self._job.isRunning()

    def _feedback_tick(self, skeleton: bool) -> None:
        """第一档（缺省 >400ms）：长任务即时反馈——骨架态或进度条。"""
        if not self._job_running():
            return
        if skeleton:
            self.show_loading()
        else:
            self._progress.setVisible(True)

    def _feedback_progress_tick(self) -> None:
        """第二档（缺省 >2s）：进度条升级为确定态（阶段 done/total）。"""
        if not self._job_running():
            return
        self._progress.setVisible(True)
        if self._job_progress is not None:
            done, total = self._job_progress
            self._progress.setRange(0, max(1, total))
            self._progress.setValue(min(done, total))

    def _feedback_log_tick(self) -> None:
        """第三档（缺省 >10s）：分步日志面板可见（worker 信号驱动）。"""
        if not self._job_running():
            return
        self._log_panel.setVisible(True)
        self._log_action.setChecked(True)
        self._set_status("长任务进行中——分步日志见下方面板")

    def _on_job_progress(self, stage: str, done: int, total: int) -> None:
        self._job_progress = (done, total)
        if self._job_running():
            self._set_status(f"{stage}（{done}/{total}）")

    def _on_job_log(self, text: str) -> None:
        self._job_log_lines.append(text)
        if self._log_panel.isVisible():
            self._log_panel.appendPlainText(text)

    def _teardown_feedback(self) -> None:
        self._progress.setVisible(False)
        self._progress.setRange(0, 0)
        self._job = None

    def _end_feedback(self, handler, result) -> None:
        self._teardown_feedback()
        handler(result)

    def _end_feedback_args(self, handler, code: str, detail: str) -> None:
        self._teardown_feedback()
        handler(code, detail)

    def job_log_lines(self) -> list[str]:
        return list(self._job_log_lines)

    # -- 减弱动效（任务 51 步骤 3） ---------------------------------------------

    def _on_motion_toggled(self, checked: bool) -> None:
        theme.set_reduce_motion(checked)
        qapp = QApplication.instance()
        if qapp is not None:
            theme.apply_theme(qapp, reduce_motion=checked)
        scale = theme.current_motion_scale()
        self._set_status(
            "减弱动效已开启：四档动效时长归零（" + "、".join(f"{k}={v}ms" for k, v in sorted(scale.items())) + "），状态变化保留"
            if checked
            else "减弱动效已关闭：恢复四档动效时长"
        )

    # -- 状态栏 ----------------------------------------------------------------

    def _set_status(self, text: str) -> None:
        self._status_label.setText(text)


def main() -> int:
    """开发预览入口（正式桌面入口 ``python -m core_system_check.ui``）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)
    theme.apply_theme(app)
    window = MainWindow()
    window.resize(1440, 900)
    window.show_data(skeleton_verdict_rows())
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
