#!/usr/bin/env python3
"""生成 Lucide 风格线性 SVG 图标集（12px / 16px 两档）。

图标是静态资源，形状用 24×24 视框描述，按目标尺寸缩放输出：

* ``assets/icons/16/<name>.svg`` —— 常规图标（工具栏、表格行、菜单）
* ``assets/icons/12/<name>.svg`` —— 小图标（徽标内联、树节点、状态角标）

描边色写成占位符 ``currentColor``，装载时由 ``core_system_check.ui.theme`` 替换成
令牌色值（Qt 的 SVG 渲染器不认 CSS 的 currentColor）。图标一律线性描边，不使用
emoji，也不使用位图缩放。

重新生成::

    python3 scripts/gen_icons.py
"""

from __future__ import annotations

import pathlib

SIZES = (12, 16)
VIEWBOX = 24

# 每个图标是一组 SVG 元素，形状取自 Lucide 的几何（MIT）。
ICONS: dict[str, list[str]] = {
    "pass": [
        '<circle cx="12" cy="12" r="10"/>',
        '<path d="m9 12 2 2 4-4"/>',
    ],
    "fail": [
        '<circle cx="12" cy="12" r="10"/>',
        '<path d="m15 9-6 6M9 9l6 6"/>',
    ],
    "manual": [
        '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/>',
        '<path d="M12 9v4"/>',
        '<path d="M12 17h.01"/>',
    ],
    "info": [
        '<circle cx="12" cy="12" r="10"/>',
        '<path d="M12 16v-4"/>',
        '<path d="M12 8h.01"/>',
    ],
    "inbox": [
        '<path d="M22 12h-6l-2 3h-4l-2-3H2"/>',
        '<path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>',
    ],
    "retry": [
        '<path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8"/>',
        '<path d="M21 3v5h-5"/>',
    ],
    "run": [
        '<path d="M6 3v18l14-9z"/>',
    ],
    "export": [
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>',
        '<path d="m7 10 5 5 5-5"/>',
        '<path d="M12 15V3"/>',
    ],
    "batch": [
        '<path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/>',
        '<rect x="8" y="2" width="8" height="4" rx="1"/>',
        '<path d="M8 11h8"/>',
        '<path d="M8 15h8"/>',
    ],
    "clause": [
        '<path d="m3 17 2 2 4-4"/>',
        '<path d="m3 7 2 2 4-4"/>',
        '<path d="M13 6h8"/>',
        '<path d="M13 12h8"/>',
        '<path d="M13 18h8"/>',
    ],
    "evidence": [
        '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/>',
        '<path d="M14 2v4a2 2 0 0 0 2 2h4"/>',
        '<path d="M10 9H8"/>',
        '<path d="M16 13H8"/>',
        '<path d="M16 17H8"/>',
    ],
    "ward": [
        '<path d="M2 4v16"/>',
        '<path d="M2 8h18a2 2 0 0 1 2 2v10"/>',
        '<path d="M2 17h20"/>',
        '<path d="M6 8v9"/>',
    ],
    "staff": [
        '<path d="M18 20a6 6 0 0 0-12 0"/>',
        '<circle cx="12" cy="10" r="4"/>',
    ],
    "clock": [
        '<circle cx="12" cy="12" r="10"/>',
        '<path d="M12 6v6l4 2"/>',
    ],
    "shield": [
        '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/>',
        '<path d="m9 12 2 2 4-4"/>',
    ],
    "chevron-right": [
        '<path d="m9 18 6-6-6-6"/>',
    ],
    "search": [
        '<circle cx="11" cy="11" r="8"/>',
        '<path d="m21 21-4.3-4.3"/>',
    ],
    "filter": [
        '<path d="M22 3H2l8 9.46V19l4 2v-8.54L22 3z"/>',
    ],
    "trend-up": [
        '<path d="M16 7h6v6"/>',
        '<path d="m22 7-8.5 8.5-5-5L2 17"/>',
    ],
    "hospital": [
        '<path d="M6 22V4a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v18Z"/>',
        '<path d="M6 12H4a2 2 0 0 0-2 2v6a2 2 0 0 0 2 2h2"/>',
        '<path d="M18 9h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-2"/>',
        '<path d="M10 6h4"/>',
        '<path d="M12 6v4"/>',
    ],
    "settings": [
        '<path d="M21 4h-7"/>',
        '<path d="M10 4H3"/>',
        '<path d="M21 12h-9"/>',
        '<path d="M8 12H3"/>',
        '<path d="M21 20h-5"/>',
        '<path d="M12 20H3"/>',
        '<path d="M14 2v4"/>',
        '<path d="M8 10v4"/>',
        '<path d="M16 18v4"/>',
    ],
}

TEMPLATE = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
    'viewBox="0 0 {viewbox} {viewbox}" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">\n'
    "  {body}\n"
    "</svg>\n"
)


def render(name: str, size: int) -> str:
    body = "\n  ".join(ICONS[name])
    return TEMPLATE.format(size=size, viewbox=VIEWBOX, body=body)


def main() -> int:
    root = pathlib.Path(__file__).resolve().parents[1]
    icons_root = root / "assets" / "icons"
    written = 0
    for size in SIZES:
        target = icons_root / str(size)
        target.mkdir(parents=True, exist_ok=True)
        for name in ICONS:
            (target / f"{name}.svg").write_text(render(name, size), encoding="utf-8")
            written += 1
    print(f"已生成 {written} 个图标：{icons_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
