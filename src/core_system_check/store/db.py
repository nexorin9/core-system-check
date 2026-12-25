# -*- coding: utf-8 -*-
"""SQLite 建表、逐版迁移、月度归档与跨表汇总（任务 49）。

设计取舍（写死在这里，后续任务 43–46 消费时不要另起一套）：

1. **只引标准库 ``sqlite3``，不引 ORM**（plan.md §1）：表少、字段直白，
   ORM 是脚手架膨胀。连接统一经 :func:`open_db`（WAL + 外键约束）。
2. **``batch_ref`` 即幂等键**：``sha256("ward|period|rule_set_version")``，
   与 spec.md §2④ 写回质控台账的 ``Idempotency-Key`` 同值——本地批次与
   台账侧的「同一份」靠同一个键对齐。批次身份是 (病区, 期间, 规则集版本)；
   **记录内容**的版本差异由缓存键承担（``store/cache.py``），同批次内容
   变化时判定行整体替换（:meth:`VerdictRepository.replace_for_batch`），
   不产生第二份批次。
3. **审计表 INSERT-only 由两层保证**：仓储接口不提供任何 UPDATE/DELETE
   方法（:class:`AuditRepository`），且建表时挂 SQLite 触发器
   ``audit_no_update`` / ``audit_no_delete``——即使有人绕过仓储直接写
   SQL 也会被数据库拒绝。更正语义 = 新行引用原行 ``audit_id``
   （``prev_audit_id`` 列），原行永远在。
4. **归档选「同库归档表」而不是「按月分表」**，理由：

   * 单文件免运维是 spec.md §5 的硬要求——按月分表会让库文件数随月份
     无限增长，只是把膨胀藏起来，没有解决；
   * 跨月汇总要同时读历史批次：归档表方案一条 ``UNION ALL`` 即可
     （:func:`compute_rollup`），分表方案要动态拼 N 张表的 DDL 与查询；
   * 审计链、确认记录留在同一个事务域里，归档不破坏「只增不改」的
     完整性；
   * ``batches_archive`` / ``verdicts_archive`` 与主表同构（多一列
     ``archived_at``），迁移函数逐版追加即可，机制简单。

5. **``period`` 口径假设**：本轮批次期间是 ``YYYY-MM`` 月频字符串，
   归档选择用字典序 ``period <= month`` 即「该月及更早」。周频抽查的
   期间编码（如 ``2026-W12``）属后续任务扩展，届时归档选择器要显式
   换成解析比较，不能沿用字典序。
"""

from __future__ import annotations

import pathlib
import re
import sqlite3
from dataclasses import dataclass
from typing import Callable, Mapping, Optional, Sequence

from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    compliance_by_clause,
)
from core_system_check.store.repo import (
    BATCH_STATES,
    STATE_CLOSED,
    STATE_PENDING_CONFIRM,
    STATE_PENDING_FETCH,
    STATE_PENDING_JUDGE,
    STATE_RECTIFYING,
    STATE_SUBMITTED,
    RollupRepository,
    _BATCHES_COLUMNS,
    _VERDICTS_COLUMNS,
    _now,
    batch_ref_of,
    row_to_verdict,
)

# 批次 6 态常量与 batch_ref_of / _now / 列序契约的**真源在 repo.py**
# （db.py 依赖 repo.py 做行映射，原语放 repo.py 才不成环）。这里再导出，
# 让 ``from core_system_check.store.db import STATE_PENDING_FETCH`` 与
# ``from core_system_check.store import ...`` 两条路径都拿得到同一份常量。

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

__all__ = [
    "BATCH_STATES",
    "STATE_CLOSED",
    "STATE_PENDING_CONFIRM",
    "STATE_PENDING_FETCH",
    "STATE_PENDING_JUDGE",
    "STATE_RECTIFYING",
    "STATE_SUBMITTED",
    "ArchiveReport",
    "archive_month",
    "batch_ref_of",
    "combine_rollups",
    "compute_rollup",
    "current_schema_version",
    "init_db",
    "open_db",
]


# ---------------------------------------------------------------------------
# 迁移机制：schema_version 表 + 逐版迁移函数。
# 新增版本 = 在 MIGRATIONS 追加 (version, fn)，fn 只接受 conn、只跑 DDL/DML；
# init_db 按「当前版本 < 目标版本」逐版应用并在同一事务里登记版本号。
# ---------------------------------------------------------------------------

_BATCHES_DDL = """
CREATE TABLE IF NOT EXISTS batches (
    batch_ref         TEXT PRIMARY KEY,
    ward_code         TEXT NOT NULL,
    period            TEXT NOT NULL,
    rule_set_version  TEXT NOT NULL,
    state             TEXT NOT NULL,
    partial_failure   INTEGER NOT NULL DEFAULT 0,
    degraded          INTEGER NOT NULL DEFAULT 0,
    pending_writeback INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE (ward_code, period, rule_set_version)
)
"""

_VERDICTS_DDL = """
CREATE TABLE IF NOT EXISTS verdicts (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_ref             TEXT NOT NULL REFERENCES batches(batch_ref) ON DELETE CASCADE,
    clause_code           TEXT NOT NULL,
    ward_code             TEXT NOT NULL,
    staff_id              TEXT NOT NULL,
    staff_name            TEXT NOT NULL DEFAULT '',
    day                   TEXT,
    is_workday            INTEGER,
    verdict               TEXT NOT NULL,
    reason_code           TEXT NOT NULL DEFAULT '',
    observed_count        INTEGER,
    threshold_json        TEXT NOT NULL DEFAULT 'null',
    fixability            TEXT NOT NULL DEFAULT '',
    basis_doc             TEXT NOT NULL DEFAULT '',
    basis_no              TEXT NOT NULL DEFAULT '',
    basis_clause          TEXT NOT NULL DEFAULT '',
    basis_text            TEXT NOT NULL DEFAULT '',
    source_file           TEXT NOT NULL DEFAULT '',
    evidence_json         TEXT NOT NULL DEFAULT '[]',
    operator_params_json  TEXT NOT NULL DEFAULT '{}',
    decision_path_json    TEXT NOT NULL DEFAULT '[]',
    rule_set_version      TEXT NOT NULL,
    denominator_note      TEXT NOT NULL DEFAULT '',
    subject_id            TEXT NOT NULL DEFAULT '',
    subject_type          TEXT NOT NULL DEFAULT '',
    created_at            TEXT NOT NULL
    -- 刻意**不加** DB 级 UNIQUE 约束：判定行的唯一性由
    -- VerdictRepository.replace_for_batch 的「整批替换」语义保证
    -- （同批次重跑先删后插，不产生第二份）。引擎的记录级判定行
    -- 允许同 (条款, 病区, 医师, 日) 多条（subject_id/subject_type
    -- 尚未全部填充，如 CS-R07 逐条会诊时限行），DB 级唯一约束会
    -- 拒掉这些合法多行——那是过度设计，撤掉。
)
"""

_CONFIRMATIONS_DDL = """
CREATE TABLE IF NOT EXISTS confirmations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_ref     TEXT NOT NULL,
    clause_code   TEXT NOT NULL,
    ward_code     TEXT NOT NULL,
    staff_id      TEXT NOT NULL,
    day           TEXT,
    confirmed_by  TEXT NOT NULL,
    confirmed_at  TEXT NOT NULL,
    snapshot_hash TEXT NOT NULL
)
"""

# 审计表：只增不改。触发器在数据库层拒绝 UPDATE/DELETE（见 _migrate_v1），
# 更正 = 新行带 prev_audit_id 引用原行。
_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS audit (
    audit_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_ref     TEXT NOT NULL DEFAULT '',
    event_type    TEXT NOT NULL,
    actor         TEXT NOT NULL DEFAULT '',
    payload_json  TEXT NOT NULL DEFAULT '{}',
    prev_audit_id INTEGER,
    created_at    TEXT NOT NULL
)
"""

_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS cache (
    cache_key      TEXT PRIMARY KEY,
    batch_ref      TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    created_at     TEXT NOT NULL
)
"""

_ROLLUPS_DDL = """
CREATE TABLE IF NOT EXISTS rollups (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    period           TEXT NOT NULL,
    rule_set_version TEXT NOT NULL,
    payload_json     TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    UNIQUE (period, rule_set_version)
)
"""

# 归档表：与主表同构，多一列 archived_at。batches_archive 保留全部标记位
# 与时间戳，verdicts_archive 保留判定行全部字段（含证据 JSON）。
# 显式整表书写（不用 replace 拼主表 DDL）：列序是归档 INSERT...SELECT 的
# 契约，改主表列时必须同步改这里，让这种同步在 diff 里显眼。
_BATCHES_ARCHIVE_DDL = """
CREATE TABLE IF NOT EXISTS batches_archive (
    batch_ref         TEXT PRIMARY KEY,
    ward_code         TEXT NOT NULL,
    period            TEXT NOT NULL,
    rule_set_version  TEXT NOT NULL,
    state             TEXT NOT NULL,
    partial_failure   INTEGER NOT NULL DEFAULT 0,
    degraded          INTEGER NOT NULL DEFAULT 0,
    pending_writeback INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    archived_at       TEXT NOT NULL
)
"""

_VERDICTS_ARCHIVE_DDL = """
CREATE TABLE IF NOT EXISTS verdicts_archive (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_ref             TEXT NOT NULL,
    clause_code           TEXT NOT NULL,
    ward_code             TEXT NOT NULL,
    staff_id              TEXT NOT NULL,
    staff_name            TEXT NOT NULL DEFAULT '',
    day                   TEXT,
    is_workday            INTEGER,
    verdict               TEXT NOT NULL,
    reason_code           TEXT NOT NULL DEFAULT '',
    observed_count        INTEGER,
    threshold_json        TEXT NOT NULL DEFAULT 'null',
    fixability            TEXT NOT NULL DEFAULT '',
    basis_doc             TEXT NOT NULL DEFAULT '',
    basis_no              TEXT NOT NULL DEFAULT '',
    basis_clause          TEXT NOT NULL DEFAULT '',
    basis_text            TEXT NOT NULL DEFAULT '',
    source_file           TEXT NOT NULL DEFAULT '',
    evidence_json         TEXT NOT NULL DEFAULT '[]',
    operator_params_json  TEXT NOT NULL DEFAULT '{}',
    decision_path_json    TEXT NOT NULL DEFAULT '[]',
    rule_set_version      TEXT NOT NULL,
    denominator_note      TEXT NOT NULL DEFAULT '',
    subject_id            TEXT NOT NULL DEFAULT '',
    subject_type          TEXT NOT NULL DEFAULT '',
    created_at            TEXT NOT NULL,
    archived_at           TEXT NOT NULL
)
"""

# 列序契约 _BATCHES_COLUMNS / _VERDICTS_COLUMNS 的真源在 repo.py（见模块头导入），
# 这里不重复定义——归档 INSERT...SELECT 与仓储 INSERT 必须用同一份列序。


def _statement(script: str) -> str:
    """补语句终止符：executescript 要求每条语句以 ``;`` 收尾。"""
    text = script.strip()
    return text if text.endswith(";") else text + ";"


def _migrate_v1(conn: sqlite3.Connection) -> None:
    """v1：全量建表（批次 / 判定 / 确认 / 审计 / 缓存键 / 汇总 / 归档表）。"""
    statements = [
        _BATCHES_DDL,
        _VERDICTS_DDL,
        _CONFIRMATIONS_DDL,
        _AUDIT_DDL,
        _CACHE_DDL,
        _ROLLUPS_DDL,
        _BATCHES_ARCHIVE_DDL,
        _VERDICTS_ARCHIVE_DDL,
        "CREATE INDEX IF NOT EXISTS ix_verdicts_batch ON verdicts(batch_ref)",
        "CREATE INDEX IF NOT EXISTS ix_verdicts_clause ON verdicts(clause_code)",
        "CREATE INDEX IF NOT EXISTS ix_confirmations_batch ON confirmations(batch_ref)",
        "CREATE INDEX IF NOT EXISTS ix_audit_batch ON audit(batch_ref)",
        "CREATE INDEX IF NOT EXISTS ix_cache_batch ON cache(batch_ref)",
        "CREATE INDEX IF NOT EXISTS ix_batches_period ON batches(period)",
        # 审计表 INSERT-only 的数据库层保证：绕过仓储直接写 SQL 也拒绝。
        # RAISE(ABORT) 在 Python sqlite3 里表现为 IntegrityError。
        "CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit BEGIN"
        " SELECT RAISE(ABORT, 'audit 表只增不改：更正须以新行引用原行 audit_id（prev_audit_id）'); END",
        "CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit BEGIN"
        " SELECT RAISE(ABORT, 'audit 表只增不改：审计行不得删除'); END",
    ]
    conn.executescript("\n".join(_statement(item) for item in statements))


MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {1: _migrate_v1}
SCHEMA_VERSION = max(MIGRATIONS)


def _ensure_meta_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL)"
    )


def current_schema_version(conn: sqlite3.Connection) -> int:
    """当前库的 schema 版本；尚未初始化时返回 0。"""
    _ensure_meta_table(conn)
    row = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
    return int(row["version"]) if row is not None else 0


def init_db(conn: sqlite3.Connection) -> int:
    """把库迁移到 :data:`SCHEMA_VERSION`。幂等：重复调用无副作用。"""
    _ensure_meta_table(conn)
    current = current_schema_version(conn)
    for version in sorted(MIGRATIONS):
        if version <= current:
            continue
        with conn:  # 每版迁移一个事务：DDL + 版本登记一起成败
            MIGRATIONS[version](conn)
            conn.execute(
                "INSERT INTO schema_version (id, version) VALUES (1, ?)"
                " ON CONFLICT(id) DO UPDATE SET version = excluded.version",
                (version,),
            )
        current = version
    return current


def open_db(path: str | pathlib.Path) -> sqlite3.Connection:
    """打开（并按需建好）一个状态库文件。

    * ``row_factory = sqlite3.Row`` —— 按列名取值，不靠下标；
    * ``journal_mode = WAL`` —— 桌面常驻形态下读（界面线程）不堵写（跑批线程）；
    * ``foreign_keys = ON`` —— 判定行对批次的引用完整性由数据库保证。
    """
    db_path = pathlib.Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    init_db(conn)
    return conn


# ---------------------------------------------------------------------------
# 月度归档
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveReport:
    """一次归档的计数（现场排障要能回答「这个月归档了多少」）。"""

    month: str
    batches: int
    verdicts: int
    cache_keys: int


def _in_placeholders(count: int) -> str:
    return ",".join("?" * count)


def archive_month(conn: sqlite3.Connection, month: str) -> ArchiveReport:
    """把 ``month`` 及更早的历史批次迁到归档表（同库归档表，理由见模块头）。

    单事务完成：批次行 + 判定行复制进 ``*_archive``（带 ``archived_at``），
    再从主表删除；**归档批次的缓存键一并删除**——缓存键是「跳过重算」的
    优化登记，历史月份不再重算，留着键反而会让重跑误命中一个主表已无
    判定行的批次。若确需重放归档批次（任务 45+ 的 replay），走显式
    「取消归档」路径重建主表行，不靠残留缓存键。
    """
    if not MONTH_RE.match(month):
        raise ValueError(f"month 必须是 YYYY-MM 形态，实际 {month!r}")
    refs = [
        row["batch_ref"]
        for row in conn.execute(
            "SELECT batch_ref FROM batches WHERE period <= ? ORDER BY batch_ref",
            (month,),
        )
    ]
    if not refs:
        return ArchiveReport(month=month, batches=0, verdicts=0, cache_keys=0)
    now = _now()
    placeholders = _in_placeholders(len(refs))
    batch_cols = ", ".join(_BATCHES_COLUMNS)
    verdict_cols = ", ".join(_VERDICTS_COLUMNS)
    with conn:
        conn.execute(
            f"INSERT INTO batches_archive ({batch_cols}, archived_at)"
            f" SELECT {batch_cols}, ? FROM batches WHERE batch_ref IN ({placeholders})",
            (now, *refs),
        )
        verdict_count = conn.execute(
            f"INSERT INTO verdicts_archive ({verdict_cols}, archived_at)"
            f" SELECT {verdict_cols}, ? FROM verdicts WHERE batch_ref IN ({placeholders})",
            (now, *refs),
        ).rowcount
        conn.execute(f"DELETE FROM verdicts WHERE batch_ref IN ({placeholders})", refs)
        conn.execute(f"DELETE FROM batches WHERE batch_ref IN ({placeholders})", refs)
        cache_count = conn.execute(
            f"DELETE FROM cache WHERE batch_ref IN ({placeholders})", refs
        ).rowcount
    return ArchiveReport(
        month=month, batches=len(refs), verdicts=int(verdict_count or 0), cache_keys=int(cache_count or 0)
    )


# ---------------------------------------------------------------------------
# 跨月汇总（rollup）：同时读主表与归档表，达成率口径复用 engine.verdicts
# （分母只计「已判定」= 达标 + 不达标；待人工单列不进分母）。
# ---------------------------------------------------------------------------


def _verdict_rows_spanning(
    conn: sqlite3.Connection, period: str, rule_set_version: str
) -> list:
    """取一个期间的全部判定行（主表 + 归档表），重建为 :class:`VerdictRow`。

    显式列出公共列（不用 ``v.*``）：归档表多一列 ``archived_at``，
    ``SELECT *`` 会让 UNION ALL 两侧列数不齐。
    """
    # 列名加 ``v.`` 限定：batch_ref 在 verdicts 与 batches 两侧都存在，不限定会歧义
    columns = ", ".join(f"v.{name}" for name in _VERDICTS_COLUMNS)
    query = (
        f"SELECT {columns} FROM verdicts v JOIN batches b ON b.batch_ref = v.batch_ref"
        " WHERE b.period = ? AND v.rule_set_version = ?"
        " UNION ALL"
        f" SELECT {columns} FROM verdicts_archive v JOIN batches_archive b ON b.batch_ref = v.batch_ref"
        " WHERE b.period = ? AND v.rule_set_version = ?"
    )
    return [
        row_to_verdict(row)
        for row in conn.execute(query, (period, rule_set_version, period, rule_set_version))
    ]


def compute_rollup(conn: sqlite3.Connection, period: str, rule_set_version: str) -> dict:
    """算一个期间的条款级汇总并落 ``rollups`` 表（同键重算 = 覆盖，幂等）。

    归档不阻断汇总：查询同时扫主表与归档表（见 :func:`_verdict_rows_spanning`），
    所以「历史批次按月归档」与「跨 6 个月汇总可增量重算」可以并存——
    增量 = 逐月重算 + :func:`combine_rollups` 合并，任一月的归档状态变化
    都不影响其他月的结果。
    """
    rows = _verdict_rows_spanning(conn, period, rule_set_version)
    batch_count = conn.execute(
        "SELECT (SELECT COUNT(*) FROM batches WHERE period = ? AND rule_set_version = ?)"
        " + (SELECT COUNT(*) FROM batches_archive WHERE period = ? AND rule_set_version = ?)",
        (period, rule_set_version, period, rule_set_version),
    ).fetchone()[0]
    clauses = compliance_by_clause(rows)
    payload = {
        "period": period,
        "rule_set_version": rule_set_version,
        "batches": int(batch_count),
        "verdict_rows": len(rows),
        "clauses": clauses,
        "pending_manual": sum(item[VERDICT_PENDING] for item in clauses.values()),
        "decided": sum(item["decided"] for item in clauses.values()),
        "failed": sum(item[VERDICT_FAIL] for item in clauses.values()),
        "passed": sum(item[VERDICT_PASS] for item in clauses.values()),
        # 本期豁免单列（任务 32 口径）：不计分子也不进分母
        "exempt": sum(item[VERDICT_EXEMPT] for item in clauses.values()),
    }
    RollupRepository(conn).put(period, rule_set_version, payload)
    conn.commit()
    return payload


def combine_rollups(payloads: Sequence[Mapping], period_label: Optional[str] = None) -> dict:
    """把多个月的汇总载荷合并成跨月汇总（计数相加、达成率按口径重算）。

    这是「跨 6 个月汇总可增量重算」的合并端：各月可独立重算
    （:func:`compute_rollup`），合并是纯函数，不依赖任何存储状态。
    """
    if not payloads:
        raise ValueError("combine_rollups 需要至少一个期间的汇总载荷")
    merged_clauses: dict[str, dict] = {}
    totals = {
        "batches": 0,
        "verdict_rows": 0,
        "pending_manual": 0,
        "decided": 0,
        "failed": 0,
        "passed": 0,
        "exempt": 0,
    }
    for payload in payloads:
        for key in totals:
            totals[key] += int(payload.get(key, 0))
        for code, stat in (payload.get("clauses") or {}).items():
            bucket = merged_clauses.setdefault(
                code,
                {VERDICT_PASS: 0, VERDICT_FAIL: 0, VERDICT_PENDING: 0, VERDICT_EXEMPT: 0, "decided": 0},
            )
            bucket[VERDICT_PASS] += int(stat.get(VERDICT_PASS, 0))
            bucket[VERDICT_FAIL] += int(stat.get(VERDICT_FAIL, 0))
            bucket[VERDICT_PENDING] += int(stat.get(VERDICT_PENDING, 0))
            bucket[VERDICT_EXEMPT] += int(stat.get(VERDICT_EXEMPT, 0))
            bucket["decided"] += int(stat.get("decided", 0))
    for bucket in merged_clauses.values():
        decided = bucket["decided"]
        bucket["rate"] = round(bucket[VERDICT_PASS] / decided, 4) if decided else 0.0
    periods = sorted(str(payload.get("period", "")) for payload in payloads)
    rule_sets = {str(payload.get("rule_set_version", "")) for payload in payloads}
    if len(rule_sets) > 1:
        # 跨科室/跨月比较必须同规则集版本（spec.md §8）；合并端不拒发，
        # 但把「口径不可比」显式写进载荷，由调用方决定拒发。
        note = "口径不可比：合并了多个 rule_set_version"
    else:
        note = ""
    return {
        "period": period_label if period_label else (f"{periods[0]}..{periods[-1]}" if len(periods) > 1 else periods[0]),
        "rule_set_version": sorted(rule_sets)[0] if len(rule_sets) == 1 else "|".join(sorted(rule_sets)),
        "months": len(payloads),
        "note": note,
        **totals,
        "clauses": merged_clauses,
    }
