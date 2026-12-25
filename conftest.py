"""pytest 根配置：把 ``src`` 挂到 ``sys.path``，让测试无需先安装本包。

不装包也能直接跑：``python -m pytest -q``；命令行则用 ``PYTHONPATH=src python -m core_system_check.cli``。
"""

from __future__ import annotations

import pathlib
import sys

SRC = pathlib.Path(__file__).resolve().parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
