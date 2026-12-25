# -*- coding: utf-8 -*-
"""三态截图（加载 / 空 / 错）离屏渲染落 ``out/``（任务 51 步骤 4）。

用法::

    python scripts/capture_screenshots.py [--out-dir out] [--width 1440 --height 900]

产物：

* ``out/ui-loading.png`` —— 加载态：判定表骨架行 + 顶部进度条（indeterminant）；
* ``out/ui-empty.png`` —— 空态：覆盖层文案具体到下一步动作（投递目录 /
  从 EMR 取数 / 载入示例批次）；
* ``out/ui-error.png`` —— 错态：错误码 + 原因 + 保留上次结果 + 重试。

窗口 1440×900（docs/DESIGN.md §9 主视口）。状态库用临时文件，**不碰**
``out/check_state.db`` 产品数据。骨架满数据截图沿用 ``tests/capture_ui_skeleton.py``
（out/ui-skeleton.png）。
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys
import tempfile

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# 必须在 import PySide6 之前设好（不依赖外部环境变量）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def capture_states(
    out_dir: str | pathlib.Path | None = None,
    width: int = 1440,
    height: int = 900,
) -> dict[str, pathlib.Path]:
    """渲染三态并落盘。返回 {状态名: 路径}。"""
    from PySide6.QtWidgets import QApplication

    from core_system_check.ui import theme
    from core_system_check.ui.main_window import MainWindow
    from core_system_check.ui.workbench import Workbench

    out = pathlib.Path(out_dir) if out_dir else PROJECT_ROOT / "out"
    out.mkdir(parents=True, exist_ok=True)

    app = QApplication.instance() or QApplication([])
    theme.apply_theme(app)

    with tempfile.TemporaryDirectory(prefix="cscc-shots-") as tmp:
        tmp_path = pathlib.Path(tmp)
        workbench = Workbench(
            tmp_path / "state.db",
            inbox_dir=tmp_path / "inbox",
            samples_dir=PROJECT_ROOT / "tests" / "samples",
            demotion_state_path=tmp_path / "demotion_state.json",
        )
        window = MainWindow(workbench)
        window.resize(width, height)
        window.show()
        for _ in range(5):
            app.processEvents()

        shots: dict[str, pathlib.Path] = {}

        # -- 空态：覆盖层文案 + 下一步动作 ----------------------------------
        window.show_empty()
        for _ in range(3):
            app.processEvents()
        path = out / "ui-empty.png"
        window.grab().save(str(path))
        shots["empty"] = path

        # -- 加载态：骨架行 + 顶部进度条（indeterminant） --------------------
        window.show_loading()
        for _ in range(3):
            app.processEvents()
        path = out / "ui-loading.png"
        window.grab().save(str(path))
        shots["loading"] = path

        # -- 错态：错误码 + 原因 + 重试 --------------------------------------
        window.show_error(
            "E_HTTP_401", "凭据位 EMR_API_TOKEN 未配置——可先投递文件到 inbox 或载入示例批次"
        )
        for _ in range(3):
            app.processEvents()
        path = out / "ui-error.png"
        window.grab().save(str(path))
        shots["error"] = path

        assert window.width() == width and window.height() == height, "视口尺寸不符"
        window.close()
        workbench.conn.close()
    return shots


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="渲染三态截图（加载/空/错）落 out/")
    parser.add_argument("--out-dir", default=None, help="输出目录（缺省 out/）")
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=900)
    args = parser.parse_args(argv)
    shots = capture_states(args.out_dir, args.width, args.height)
    for name, path in shots.items():
        size = path.stat().st_size
        print(f"截图已保存：{path}（{name} 态，{size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())