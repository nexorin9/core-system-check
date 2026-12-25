# -*- coding: utf-8 -*-
"""桌面入口：``python -m core_system_check.ui``（任务 48 / 51）。

主窗口 + 系统托盘常驻 + 投递目录监听 + 定时批次——交付形态是「桌面常驻小工具」
（plan.md §2：现场岗位不需要开终端；投递目录监听 + 定时批次满足「常态在做什么、
状态落在哪里」）。

启动顺序：

1. ``QApplication`` + ``theme.apply_theme``（令牌 QSS，reduce-motion 开关缺省关）；
2. :class:`Workbench`（状态库缺省 ``out/check_state.db``，单文件免运维）；
3. :class:`MainWindow`（五分区 + 真实接线）；
4. **首启引导**：状态库无批次时自动载入示例批次（打开窗口即见满数据判定表，
   任务 13 步骤 4——对标商业项目：不能只有空壳/登录页）；
5. :class:`InboxWatcher`（投递目录监听 + 重启续跑 + 定时扫描）与
   :class:`TrayController`（托盘不可用时如实报告，不炸启动）；
6. ``app.exec()`` 常驻。

退出：托盘「退出」或关闭窗口 → ``watcher.shutdown()`` 收尾在跑任务。
"""

from __future__ import annotations

import sys
from typing import Optional

from PySide6.QtWidgets import QApplication

from core_system_check.ui import theme
from core_system_check.ui.main_window import MainWindow
from core_system_check.ui.watcher import InboxWatcher, TrayController
from core_system_check.ui.workbench import Workbench


def build_desktop(
    argv: Optional[list[str]] = None,
    *,
    db_path=None,
    inbox_dir=None,
    auto_start: bool = True,
) -> tuple[QApplication, MainWindow, Workbench, InboxWatcher, TrayController]:
    """装配桌面三件套（应用 / 主窗口 / 状态库 + 监听 + 托盘）。

    测试可注入 ``db_path`` / ``inbox_dir`` 与 ``auto_start=False`` 做确定性装配。
    """
    app = QApplication.instance() or QApplication(argv if argv is not None else sys.argv)
    theme.apply_theme(app)
    workbench = Workbench(db_path, inbox_dir=inbox_dir)
    window = MainWindow(workbench)
    window.resize(1440, 900)

    watcher = InboxWatcher(workbench, debounce_ms=500, interval_s=30.0, auto_start=False)
    tray = TrayController(workbench, window=window, watcher=watcher, inbox_dir=workbench.inbox_dir)

    # 批次完成后刷新队列与托盘徽标（信号回主线程）
    watcher.batch_finished.connect(lambda *_args: window.refresh_batches())
    watcher.idle.connect(tray.refresh)
    # 错态「重试」接 watcher 重跑（任务 51 步骤 2）
    window.set_watcher(watcher)

    if auto_start:
        watcher.start()  # 重启续跑 + 定时扫描
        if not workbench.list_batches():
            # 首启引导：无批次 → 载入示例批次（满数据判定表）
            window.load_sample_batch()

    window.show()
    tray.attach()  # offscreen 等无托盘平台返回 None（如实报告，不炸启动）
    return app, window, workbench, watcher, tray


def main(argv: Optional[list[str]] = None) -> int:
    _app, _window, _workbench, watcher, _tray = build_desktop(argv)
    try:
        return _app.exec()
    finally:
        watcher.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
