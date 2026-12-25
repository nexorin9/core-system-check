# -*- coding: utf-8 -*-
"""docs/screenshots/ 真实运行截图采集（任务 14）。

四态 × 两档视口 = 8 张真实窗口渲染截图（offscreen grab，非设计稿非概念图）：

* ``main-full-{W}x{H}.png``  —— 主屏满数据：载入示例批次（tests/samples 种子数据
  真跑判定流水线）后的工作台，判定表有真实判定行；
* ``empty-{W}x{H}.png``      —— 空态：覆盖层文案具体到下一步动作；
* ``loading-{W}x{H}.png``    —— 加载态：骨架行 + 顶部进度条；
* ``error-{W}x{H}.png``      —— 错态：错误码 + 原因 + 重试。

视口两档：**1440×900**（docs/DESIGN.md §9 主视口）与 **1024×720**（窄窗口不塌）。
Web 视口 768/390 本桌面产品不适用（DESIGN.md §9 已记偏离）。

用法::

    python scripts/capture_docs_screenshots.py            # 落 docs/screenshots/
    python scripts/capture_docs_screenshots.py --out-dir out   # 调试落 out/

状态库用临时文件，**不碰** ``out/check_state.db`` 产品数据。
截图前置条件：金标准回归全绿（``pytest tests/test_gold_matrix.py -q`` 三数达门槛）——
由主代理在采集前执行并留运行日志（round 根 logs/），脚本本身不跑 pytest。
"""

from __future__ import annotations

import argparse
import os
import pathlib
import sys
import tempfile
import time

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# 必须在 import PySide6 之前设好（不依赖外部环境变量）
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

VIEWPORTS = ((1440, 900), (1024, 720))


def _wait_for_sample_batch(window, workbench, app, timeout_s: float = 60.0) -> str:
    """等示例批次跑完（BatchJob 工作线程落库），返回 batch_ref。"""
    window.load_sample_batch()
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.05)
        batches = workbench.list_batches()
        if batches:
            ref = batches[0].batch_ref
            ledger = workbench.ledger_for(ref)
            if ledger.row_count > 0:
                # 再等一拍，确认行集稳定（写入完成）
                time.sleep(0.2)
                app.processEvents()
                return ref
    raise TimeoutError("示例批次在限时内未完成——检查 BatchJob 工作线程")


def capture_all(out_dir: pathlib.Path) -> list[pathlib.Path]:
    from PySide6.QtWidgets import QApplication

    from core_system_check.ui import theme
    from core_system_check.ui.main_window import MainWindow
    from core_system_check.ui.workbench import Workbench

    out_dir.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    theme.apply_theme(app)

    shots: list[pathlib.Path] = []
    # 不用 TemporaryDirectory 上下文管理器：BatchJob 工作线程的连接在 Windows 上
    # 可能仍持有 DB 文件，退出时清理会抛 PermissionError——改手动 best-effort 清理。
    import shutil

    tmp_path = pathlib.Path(tempfile.mkdtemp(prefix="cscc-docs-"))
    try:
        for width, height in VIEWPORTS:
            workbench = Workbench(
                tmp_path / f"state-{width}.db",
                inbox_dir=tmp_path / f"inbox-{width}",
                samples_dir=PROJECT_ROOT / "tests" / "samples",
                demotion_state_path=tmp_path / f"demotion-{width}.json",
            )
            window = MainWindow(workbench)
            window.resize(width, height)
            window.show()
            for _ in range(5):
                app.processEvents()

            # -- 主屏满数据：真跑示例批次判定 --------------------------------
            ref = _wait_for_sample_batch(window, workbench, app)
            window.refresh_batches()
            for _ in range(10):
                app.processEvents()
            time.sleep(0.2)
            for _ in range(10):
                app.processEvents()
            path = out_dir / f"main-full-{width}x{height}.png"
            assert window.grab().save(str(path)), f"截图保存失败：{path}"
            shots.append(path)
            print(f"[满数据] {path.name}（批次 {ref[:12]}…，{width}x{height}）")

            # -- 空态 ----------------------------------------------------------
            window.show_empty()
            for _ in range(5):
                app.processEvents()
            path = out_dir / f"empty-{width}x{height}.png"
            assert window.grab().save(str(path)), f"截图保存失败：{path}"
            shots.append(path)
            print(f"[空态]   {path.name}（{width}x{height}）")

            # -- 加载态 --------------------------------------------------------
            window.show_loading()
            for _ in range(5):
                app.processEvents()
            path = out_dir / f"loading-{width}x{height}.png"
            assert window.grab().save(str(path)), f"截图保存失败：{path}"
            shots.append(path)
            print(f"[加载态] {path.name}（{width}x{height}）")

            # -- 错态 ----------------------------------------------------------
            window.show_error(
                "E_HTTP_401",
                "凭据位 EMR_API_TOKEN 未配置——已保留上次结果；可投递文件到 inbox 或点『重试』",
            )
            for _ in range(5):
                app.processEvents()
            path = out_dir / f"error-{width}x{height}.png"
            assert window.grab().save(str(path)), f"截图保存失败：{path}"
            shots.append(path)
            print(f"[错态]   {path.name}（{width}x{height}）")

            assert window.width() == width and window.height() == height, "视口尺寸不符"
            window.close()
            workbench.conn.close()
    finally:
        # best-effort：工作线程连接可能仍持有 DB 文件，Windows 下清理失败不阻塞产物
        time.sleep(0.3)
        shutil.rmtree(tmp_path, ignore_errors=True)
    return shots


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="采集 docs/screenshots/ 真实运行截图（任务 14）")
    parser.add_argument("--out-dir", default=None, help="输出目录（缺省 docs/screenshots/）")
    args = parser.parse_args(argv)
    out = pathlib.Path(args.out_dir) if args.out_dir else PROJECT_ROOT / "docs" / "screenshots"
    shots = capture_all(out)
    print(f"共 {len(shots)} 张截图落 {out}：")
    for path in shots:
        print(f"  {path.name}  {path.stat().st_size} 字节")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())