# -*- coding: utf-8 -*-
"""骨架布局工具：令牌 → 像素值 / 字体（任务 4）。

界面代码里除 ``0`` / ``1px`` / ``100%`` 外不出现裸色值、裸字号、裸间距
（``uis/UI_BASELINE.md`` 第一节第 1 条）。本模块是唯一的取值通道：

* :func:`px` —— 把 ``space.2`` 这类尺寸令牌（``"8px"``）解析成整数像素；
* :func:`font_families` —— 把字体族令牌（带引号与回退链）拆成 QFont 族列表；
* :func:`mono_font` —— 等宽字体（``font.mono``）+ ``tnum`` 特性
  （``theme.apply_tabular_nums``，数值列等宽对齐的 Qt 等价做法）。

令牌在模块导入时加载一次（只读，无副作用）；缺键直接抛 ``TokenError``，
不给默认值兜底——与 :mod:`core_system_check.ui.theme` 同一纪律。
"""

from __future__ import annotations

from typing import List

from core_system_check.ui import theme

_TOKENS = theme.load_tokens()


def tokens() -> theme.Tokens:
    """只读令牌表（界面代码取值唯一入口）。"""
    return _TOKENS


def px(key: str) -> int:
    """尺寸令牌 → 整数像素（``"8px"`` → ``8``）。"""
    value = str(_TOKENS[key]).strip()
    if value.endswith("px"):
        value = value[:-2]
    return int(float(value))


def font_families(key: str) -> List[str]:
    """字体族令牌 → QFont 回退族列表（去引号、去空格、保顺序）。"""
    raw = str(_TOKENS[key])
    families: List[str] = []
    for part in raw.split(","):
        name = part.strip().strip('"').strip("'").strip()
        if name:
            families.append(name)
    return families


def mono_font(size_key: str = "font.size-sm"):
    """等宽字体 + ``tnum`` 特性（条款号 / 行号 / 证据行 / 数值列用）。"""
    from PySide6.QtGui import QFont

    font = QFont()
    font.setFamilies(font_families("font.mono"))
    font.setPixelSize(px(size_key))
    return theme.apply_tabular_nums(font)
