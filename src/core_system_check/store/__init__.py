# -*- coding: utf-8 -*-
"""存储层（任务 49 · M-H 界面装配 1/6）：SQLite 单文件 + 增量缓存 + 月度归档。

状态必须活过进程重启——这决定产品是「跑一次就退的脚本」还是「常驻工具」。
本包只引标准库 ``sqlite3``，不引 ORM（表少，避免脚手架膨胀，见 plan.md §1）。

模块分工（对齐 plan.md §3 目录结构 ``store/ db.py cache.py repo.py``）：

* :mod:`core_system_check.store.db` —— 建表与逐版迁移、批次 6 态常量、
  月度归档 :func:`archive_month`、跨表汇总 :func:`compute_rollup` /
  :func:`combine_rollups`。
* :mod:`core_system_check.store.repo` —— 五个最小可用仓储接口：
  :class:`BatchRepository` / :class:`VerdictRepository` /
  :class:`AuditRepository`（INSERT-only）/ :class:`CacheRepository` /
  :class:`RollupRepository`，外加确认记录 :class:`ConfirmationRepository`。
* :mod:`core_system_check.store.cache` —— 增量缓存键
  ``sha256(病区|期间|记录内容|规则集版本)`` 与 ``should_skip`` /
  ``mark_cached`` / ``lookup`` 语义。

事务边界约定：**仓储的写方法不自行 commit**，由调用方控制事务
（批次级原子性：判定行 + 审计 + 缓存键落进同一个事务）；
:func:`archive_month` 与 :func:`compute_rollup` 是顶层操作，自行提交。
"""

from core_system_check.store.cache import (
    cache_key,
    compute_cache_key,
    content_digest,
    lookup,
    mark_cached,
    normalize_records,
    should_skip,
)
from core_system_check.store.db import (
    BATCH_STATES,
    STATE_CLOSED,
    STATE_PENDING_CONFIRM,
    STATE_PENDING_FETCH,
    STATE_PENDING_JUDGE,
    STATE_RECTIFYING,
    STATE_SUBMITTED,
    ArchiveReport,
    archive_month,
    combine_rollups,
    compute_rollup,
    current_schema_version,
    init_db,
    open_db,
)
from core_system_check.store.repo import (
    AuditRepository,
    BatchRecord,
    BatchRepository,
    CacheEntry,
    CacheRepository,
    ConfirmationRepository,
    RollupRepository,
    VerdictRepository,
    row_to_verdict,
    verdict_snapshot_hash,
    verdict_to_insert_params,
)

__all__ = [
    "BATCH_STATES",
    "STATE_CLOSED",
    "STATE_PENDING_CONFIRM",
    "STATE_PENDING_FETCH",
    "STATE_PENDING_JUDGE",
    "STATE_RECTIFYING",
    "STATE_SUBMITTED",
    "ArchiveReport",
    "AuditRepository",
    "BatchRecord",
    "BatchRepository",
    "CacheEntry",
    "CacheRepository",
    "ConfirmationRepository",
    "RollupRepository",
    "VerdictRepository",
    "archive_month",
    "cache_key",
    "combine_rollups",
    "compute_cache_key",
    "compute_rollup",
    "content_digest",
    "current_schema_version",
    "init_db",
    "lookup",
    "mark_cached",
    "normalize_records",
    "open_db",
    "row_to_verdict",
    "should_skip",
    "verdict_snapshot_hash",
    "verdict_to_insert_params",
]
