"""桌面界面层。

本包只放「界面怎么长」的东西：设计令牌到 QSS 的渲染、图标装载、动效时长。
业务判定逻辑不在这里，界面也不自己算结论——界面只读判定行、只写确认动作。

导出用 PEP 562 惰性加载实现（``python -m core_system_check.ui.theme`` 时不会因为
包初始化提前导入子模块而触发 runpy 警告）。
"""

from typing import Any

_EXPORTS = {
    "DEFAULT_QSS_PATH",
    "DEFAULT_TOKENS_PATH",
    "ICONS_DIR",
    "TokenError",
    "Tokens",
    "apply_tabular_nums",
    "apply_theme",
    "check_qss",
    "icon_path",
    "icon_pixmap",
    "icon_svg_bytes",
    "icons_dir",
    "load_tokens",
    "motion_scale",
    "render_qss",
    "render_tokens_css",
    "write_qss",
    "write_tokens_css",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        from core_system_check.ui import theme

        return getattr(theme, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
