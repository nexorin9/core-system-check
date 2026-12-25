#!/usr/bin/env python3
"""把真实运行的 CLI 输出渲染成实测截图。

界面骨架落地前，本产品唯一真实可跑的界面是运维通道（``python -m core_system_check.cli``）。
本脚本**实跑**该命令，捕获它的真实 stdout / stderr 与真实导出的底稿片段，再渲染成 PNG，
落到 ``docs/screenshots/``。

截图内容全部来自真实运行结果，不做任何美化改写；渲染只用设计令牌里的字体与颜色。

用法::

    QT_QPA_PLATFORM=offscreen python3 scripts/capture_cli_output.py
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
SHOTS_DIR = PROJECT_ROOT / "docs" / "screenshots"
SAMPLE = "tests/samples/ward_round_export.csv"

sys.path.insert(0, str(PROJECT_ROOT / "src"))

from core_system_check.ui import theme  # noqa: E402


def run_cli(args: list[str]) -> tuple[str, int]:
    """实跑 CLI，返回真实输出文本与退出码。"""
    proc = subprocess.run(
        [sys.executable, "-m", "core_system_check.cli", *args],
        cwd=PROJECT_ROOT,
        env={"PYTHONPATH": str(PROJECT_ROOT / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"},
        capture_output=True,
        text=True,
    )
    return (proc.stdout + proc.stderr).strip(), proc.returncode


def render_text(title: str, body: str, out_path: pathlib.Path, tokens) -> None:
    """把一段真实输出渲染成 PNG（等宽字体 + 令牌配色）。"""
    from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QImage, QPainter

    mono_family = "Menlo"
    available = set(QFontDatabase.families())
    for candidate in ("Menlo", "Consolas", "SFMono-Regular", "DejaVu Sans Mono"):
        if candidate in available:
            mono_family = candidate
            break

    lines = body.splitlines() or ["(无输出)"]
    font = QFont(mono_family)
    font.setStyleHint(QFont.StyleHint.TypeWriter)
    font.setPixelSize(13)
    metrics = QFontMetrics(font)
    line_height = metrics.height() + 5
    padding = 24
    text_width = max([metrics.horizontalAdvance(line) for line in lines] + [metrics.horizontalAdvance(title)])
    width = min(2000, max(760, text_width + padding * 2))
    header_height = line_height + padding
    height = header_height + len(lines) * line_height + padding

    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor(tokens["color.background"]))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

    painter.setFont(font)
    painter.setPen(QColor(tokens["color.text-muted"]))
    painter.drawText(padding, padding + metrics.ascent(), title)

    painter.setPen(QColor(tokens["color.text"]))
    y = header_height + metrics.ascent()
    for line in lines:
        painter.drawText(padding, y, line)
        y += line_height

    painter.setPen(QColor(tokens["color.border"]))
    painter.drawRect(0, 0, width - 1, height - 1)
    painter.end()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(str(out_path))
    print(f"已写入：{out_path}")


def main() -> int:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])  # 离屏渲染，需要先有应用实例
    tokens = theme.load_tokens()
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)

    output, code = run_cli(["check", "--sample", SAMPLE, "--rule-set", "v1"])
    render_text(
        f"$ python -m core_system_check.cli check --sample {SAMPLE} --rule-set v1    （退出码 {code}）",
        output,
        SHOTS_DIR / "cli-check-batch.png",
        tokens,
    )

    ledger = (PROJECT_ROOT / "out" / "verdicts.csv").read_text(encoding="utf-8")
    head = "\n".join(ledger.splitlines()[:9])
    render_text(
        "$ head -9 out/verdicts.csv    （本批核查底稿真实片段）",
        head,
        SHOTS_DIR / "cli-verdict-ledger.png",
        tokens,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
