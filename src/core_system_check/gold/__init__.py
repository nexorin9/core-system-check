"""金标准夹具工具：schema、加载与校验。

金标准（``tests/gold/``）是「判得对」的唯一证据。它与规则生成器**物理分开**：
夹具由人工逐条读原始导出后标注，**禁止**由规则生成器产出 —— 生成器按规则造数、
规则当然全过，那是自证循环。合成压力集另放 ``tests/stress/``，规模底座另放
``tests/scale/``，三者不混。

本模块提供三件事：

1. :func:`load_gold_cases` —— 读取 ``tests/gold/cases/*.json`` 并逐条校验；
2. :class:`BasisIndex` —— 把产品自带的依据正文（``clauses/basis/core_systems_18.txt``）
   解析成「制度 → 节 → 条款项」索引，校验每条夹具的依据能**回指到原文**；
3. :class:`GoldCase` —— 夹具的数据模型（供后续对拍运行器消费）。
"""

from core_system_check.gold.schema import (
    ANNOTATION_SOURCE,
    ANNOTATOR_ROLES,
    GOLD_VERDICTS,
    NEGATIVE_KINDS,
    BasisIndex,
    GoldCase,
    GoldFixtureError,
    load_gold_cases,
    load_basis_index,
)

__all__ = [
    "ANNOTATION_SOURCE",
    "ANNOTATOR_ROLES",
    "GOLD_VERDICTS",
    "NEGATIVE_KINDS",
    "BasisIndex",
    "GoldCase",
    "GoldFixtureError",
    "load_gold_cases",
    "load_basis_index",
]
