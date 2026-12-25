# -*- coding: utf-8 -*-
"""离屏渲染主窗口骨架截图 → ``out/ui-skeleton.png``（任务 4 步骤 7）。

用法::

    python tests/capture_ui_skeleton.py [--out out/ui-skeleton.png]

测试 ``tests/test_ui_skeleton.py`` 复用 :func:`capture` 做同一份断言
（五分区尺寸非 0 + 截图落盘）。窗口 1440×900（docs/DESIGN.md §9 视口）。
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# 必须在 import PySide6 之前设好（测试不依赖外部环境变量）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def capture(out_path=None, width: int = 1440, height: int = 900):
    """渲染主窗口（满数据骨架态）并保存截图。返回 (路径, 窗口, app)。"""
    from PySide6.QtWidgets import QApplication

    from core_system_check.ui import theme
    from core_system_check.ui.main_window import MainWindow, skeleton_verdict_rows

    out = pathlib.Path(out_path) if out_path else PROJECT_ROOT / "out" / "ui-skeleton.png"
    app = QApplication.instance() or QApplication([])
    theme.apply_theme(app)
    window = MainWindow()
    window.resize(width, height)
    window.show_data(skeleton_verdict_rows())
    window.show()
    # 离屏平台下让布局/绘制走完：多轮 processEvents 直到尺寸稳定
    for _ in range(5):
        app.processEvents()
    out.parent.mkdir(parents=True, exist_ok=True)
    pixmap = window.grab()
    pixmap.save(str(out))
    return out, window, app


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="渲染主窗口骨架截图")
    parser.add_argument("--out", default=None, help="输出路径（缺省 out/ui-skeleton.png）")
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=900)
    args = parser.parse_args(argv)
    out, window, _app = capture(args.out, args.width, args.height)
    size = out.stat().st_size
    print(f"截图已保存：{out}（{size} 字节，窗口 {window.width()}x{window.height()}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
