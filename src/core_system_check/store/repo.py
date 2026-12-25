# -*- coding: utf-8 -*-
"""最小可用仓储接口（任务 49，供任务 43–46 消费）。

五个仓储 + 一个确认记录仓储，接口命名对齐职责：

* :class:`BatchRepository` —— 批次（``get_or_create`` / ``get`` / ``set_state`` /
  ``set_flags`` / ``list_all``）。状态跃迁规则不在这里（任务 45 workflow/states.py），
  这里只做存取与标记位。
* :class:`VerdictRepository` —— 判定行（``replace_for_batch`` 整批替换 /
  ``list_for_batch`` 重建 :class:`VerdictRow` / ``count_for_batch``）。
* :class:`AuditRepository` —— **INSERT-only**：只有 ``append`` / ``correct`` /
  查询方法，没有任何 UPDATE/DELETE 接口；更正以新行引用原行 ``audit_id``。
  数据库层另有触发器兜底（见 db.py ``_migrate_v1``）。
* :class:`CacheRepository` —— 增量缓存键登记（``lookup`` / ``mark_cached`` /
  ``list_for_batch`` / ``delete_for_batch``）。
* :class:`RollupRepository` —— 汇总载荷（``put`` 同键覆盖 / ``get`` / ``list_all``）。
* :class:`ConfirmationRepository` —— 确认记录（``add`` / ``latest_for`` /
  ``list_for_batch``；任务 43–46 有限扩展 ``add_record`` / ``latest_natural`` /
  ``withdraw`` / ``withdraw_all_for_batch``）。确认登记「谁在何时确认了哪一行、
  确认时行长什么样（snapshot_hash）」；撤回痕迹由审计链承载（workflow/audit.py）。

事务边界：本模块写方法**不自行 commit**，由调用方控制（批次级原子性）；
例外说明见 :mod:`core_system_check.store.db` 模块头。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence

from core_system_check.engine.verdicts import EvidenceRef, VerdictRow

# ---------------------------------------------------------------------------
# 共享原语（放在本模块而不是 db.py：db.py 依赖本模块做行映射，反向依赖会成环。
# db.py 从这里导入并在自己的命名空间再导出，公共 API 形态不变。）
# ---------------------------------------------------------------------------

#: 批次 6 态（spec.md §5 业务状态生命周期）。状态**跃迁**规则属任务 45
#: workflow/states.py；存储层只定义常量与存取，不做跃迁校验，避免越权。
STATE_PENDING_FETCH = "待取数"
STATE_PENDING_JUDGE = "待判定"
STATE_PENDING_CONFIRM = "待科室确认"
STATE_SUBMITTED = "已提交"
STATE_RECTIFYING = "整改中"
STATE_CLOSED = "已闭环"

BATCH_STATES: tuple[str, ...] = (
    STATE_PENDING_FETCH,
    STATE_PENDING_JUDGE,
    STATE_PENDING_CONFIRM,
    STATE_SUBMITTED,
    STATE_RECTIFYING,
    STATE_CLOSED,
)

# 「部分失败」「降级批」「待写回」是可与主状态**并存**的标记位（bit），不是状态。

_STATE_SET = frozenset(BATCH_STATES)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def batch_ref_of(ward_code: str, period: str, rule_set_version: str) -> str:
    """批次引用 = 写回幂等键（spec.md §2④）：sha256("病区|期间|规则集版本")。

    三个成分都是受控短 token（不含 ``|``），用字面 ``|`` 拼接与规范同形。
    """
    material = f"{ward_code}|{period}|{rule_set_version}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


#: 主表列序契约：verdicts_archive / batches_archive 的 INSERT...SELECT 依赖它，
#: 改表结构时必须同步改 db.py 的 DDL 与这里的列序。
_BATCHES_COLUMNS = (
    "batch_ref", "ward_code", "period", "rule_set_version", "state",
    "partial_failure", "degraded", "pending_writeback", "created_at", "updated_at",
)

_VERDICTS_COLUMNS = (
    "id", "batch_ref", "clause_code", "ward_code", "staff_id", "staff_name",
    "day", "is_workday", "verdict", "reason_code", "observed_count", "threshold_json",
    "fixability", "basis_doc", "basis_no", "basis_clause", "basis_text",
    "source_file", "evidence_json", "operator_params_json", "decision_path_json",
    "rule_set_version", "denominator_note", "subject_id", "subject_type", "created_at",
)


# ---------------------------------------------------------------------------
# 记录载体（与表结构一一对应；界面与导出只认这些 dataclass，不直接碰 Row）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BatchRecord:
    """一个核查批次。``batch_ref`` 即写回幂等键（db.batch_ref_of）。"""

    batch_ref: str
    ward_code: str
    period: str
    rule_set_version: str
    state: str
    partial_failure: bool = False
    degraded: bool = False
    pending_writeback: bool = False
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "batch_ref": self.batch_ref,
            "ward_code": self.ward_code,
            "period": self.period,
            "rule_set_version": self.rule_set_version,
            "state": self.state,
            "partial_failure": self.partial_failure,
            "degraded": self.degraded,
            "pending_writeback": self.pending_writeback,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class CacheEntry:
    """一条缓存键登记：键 → 批次 + 内容摘要。"""

    cache_key: str
    batch_ref: str
    content_digest: str
    created_at: str = ""


@dataclass(frozen=True)
class AuditRecord:
    """一条审计行。``prev_audit_id`` 非空表示「本行是对原行的更正」。"""

    audit_id: int
    batch_ref: str
    event_type: str
    actor: str
    payload: dict
    prev_audit_id: Optional[int]
    created_at: str


@dataclass(frozen=True)
class ConfirmationRecord:
    """一条确认记录（科主任确认动作的登记，确认时判定行的快照哈希）。"""

    id: int
    batch_ref: str
    clause_code: str
    ward_code: str
    staff_id: str
    day: str
    confirmed_by: str
    confirmed_at: str
    snapshot_hash: str


# ---------------------------------------------------------------------------
# 判定行 ↔ 表行 的映射（达成率口径与缓存结论比对都用 VerdictRow 本体）
# ---------------------------------------------------------------------------


def _evidence_to_json(evidence: Iterable[EvidenceRef]) -> str:
    return json.dumps(
        [
            {
                "source_file": item.source_file,
                "line_no": item.line_no,
                "text": item.text,
                "record_id": item.record_id,
            }
            for item in evidence
        ],
        ensure_ascii=False,
        sort_keys=True,
    )


def _evidence_from_json(raw: str) -> tuple[EvidenceRef, ...]:
    items = json.loads(raw)
    return tuple(
        EvidenceRef(
            source_file=item.get("source_file", ""),
            line_no=int(item.get("line_no", 0)),
            text=item.get("text", ""),
            record_id=item.get("record_id", ""),
        )
        for item in items
    )


def verdict_to_insert_params(row: VerdictRow, batch_ref: str, created_at: str) -> tuple:
    """VerdictRow → verdicts 表 INSERT 参数（列序与 ``_VERDICTS_COLUMNS`` 对齐，去掉 id）。

    与任务 32 扩展后的模型对齐：``day`` 可空（拒判行归不到日）；
    ``threshold`` 随算子形态是 int / dict / list / None，一律 JSON 落列
    （``threshold_json``），不做有损拍平；``denominator_note`` /
    ``subject_id`` / ``subject_type`` 随行走（分母口径说明与判定对象回指）。
    """
    return (
        batch_ref,
        row.clause_code,
        row.ward_code,
        row.staff_id,
        row.staff_name,
        None if row.day is None else row.day.isoformat(),
        None if row.is_workday is None else int(row.is_workday),
        row.verdict,
        row.reason_code,
        row.observed_count,
        json.dumps(row.threshold, ensure_ascii=False, sort_keys=True),
        row.fixability,
        row.basis_doc,
        row.basis_no,
        row.basis_clause,
        row.basis_text,
        row.source_file,
        _evidence_to_json(row.evidence),
        json.dumps(row.operator_params, ensure_ascii=False, sort_keys=True),
        json.dumps(list(row.decision_path), ensure_ascii=False),
        row.rule_set_version,
        row.denominator_note,
        row.subject_id,
        row.subject_type,
        created_at,
    )


def row_to_verdict(row: sqlite3.Row) -> VerdictRow:
    """verdicts / verdicts_archive 表行 → VerdictRow（逐字段还原）。"""
    return VerdictRow(
        clause_code=row["clause_code"],
        basis_doc=row["basis_doc"],
        basis_no=row["basis_no"],
        basis_clause=row["basis_clause"],
        basis_text=row["basis_text"],
        ward_code=row["ward_code"],
        staff_id=row["staff_id"],
        staff_name=row["staff_name"],
        day=None if row["day"] is None else date.fromisoformat(row["day"]),
        is_workday=None if row["is_workday"] is None else bool(row["is_workday"]),
        verdict=row["verdict"],
        reason_code=row["reason_code"],
        observed_count=row["observed_count"],
        threshold=json.loads(row["threshold_json"]),
        fixability=row["fixability"],
        rule_set_version=row["rule_set_version"],
        source_file=row["source_file"],
        evidence=_evidence_from_json(row["evidence_json"]),
        operator_params=json.loads(row["operator_params_json"]),
        decision_path=tuple(json.loads(row["decision_path_json"])),
        denominator_note=row["denominator_note"],
        subject_id=row["subject_id"],
        subject_type=row["subject_type"],
    )


def verdict_snapshot_hash(row: VerdictRow) -> str:
    """判定行的规范化快照哈希（确认时点存证；行内容变了哈希就对不上）。"""
    material = json.dumps(
        {
            "clause_code": row.clause_code,
            "ward_code": row.ward_code,
            "staff_id": row.staff_id,
            "day": None if row.day is None else row.day.isoformat(),
            "verdict": row.verdict,
            "reason_code": row.reason_code,
            "observed_count": row.observed_count,
            "threshold": json.dumps(row.threshold, ensure_ascii=False, sort_keys=True),
            "rule_set_version": row.rule_set_version,
            "evidence": _evidence_to_json(row.evidence),
            "operator_params": json.dumps(row.operator_params, ensure_ascii=False, sort_keys=True),
            "decision_path": json.dumps(list(row.decision_path), ensure_ascii=False),
            "denominator_note": row.denominator_note,
            "subject_id": row.subject_id,
            "subject_type": row.subject_type,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _batch_from_row(row: sqlite3.Row) -> BatchRecord:
    return BatchRecord(
        batch_ref=row["batch_ref"],
        ward_code=row["ward_code"],
        period=row["period"],
        rule_set_version=row["rule_set_version"],
        state=row["state"],
        partial_failure=bool(row["partial_failure"]),
        degraded=bool(row["degraded"]),
        pending_writeback=bool(row["pending_writeback"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# ---------------------------------------------------------------------------
# BatchRepository
# ---------------------------------------------------------------------------


class BatchRepository:
    """批次存取。``get_or_create`` 以 (病区, 期间, 规则集版本) 为身份。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def get_or_create(
        self,
        ward_code: str,
        period: str,
        rule_set_version: str,
        state: str = STATE_PENDING_FETCH,
    ) -> BatchRecord:
        """取或建批次。已存在时**原样返回**（不改 updated_at——取或建不是修改）。"""
        if state not in _STATE_SET:
            raise ValueError(f"未知批次状态 {state!r}；合法状态：{sorted(_STATE_SET)}")
        batch_ref = batch_ref_of(ward_code, period, rule_set_version)
        now = _now()
        self._conn.execute(
            "INSERT INTO batches (batch_ref, ward_code, period, rule_set_version, state,"
            " partial_failure, degraded, pending_writeback, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?, ?)"
            " ON CONFLICT(batch_ref) DO NOTHING",
            (batch_ref, ward_code, period, rule_set_version, state, now, now),
        )
        record = self.get(batch_ref)
        assert record is not None  # ON CONFLICT DO NOTHING 之后必有一行
        return record

    def get(self, batch_ref: str) -> Optional[BatchRecord]:
        row = self._conn.execute(
            "SELECT * FROM batches WHERE batch_ref = ?", (batch_ref,)
        ).fetchone()
        return _batch_from_row(row) if row is not None else None

    def set_state(self, batch_ref: str, state: str) -> BatchRecord:
        """置状态（跃迁合法性校验属任务 45 状态机；这里只写库并刷 updated_at）。"""
        if state not in _STATE_SET:
            raise ValueError(f"未知批次状态 {state!r}；合法状态：{sorted(_STATE_SET)}")
        cursor = self._conn.execute(
            "UPDATE batches SET state = ?, updated_at = ? WHERE batch_ref = ?",
            (state, _now(), batch_ref),
        )
        if cursor.rowcount == 0:
            raise KeyError(f"批次不存在：{batch_ref}")
        record = self.get(batch_ref)
        assert record is not None
        return record

    def set_flags(
        self,
        batch_ref: str,
        partial_failure: Optional[bool] = None,
        degraded: Optional[bool] = None,
        pending_writeback: Optional[bool] = None,
    ) -> BatchRecord:
        """置标记位（None = 不动）。标记位与主状态并存，不是状态。"""
        assignments: list[str] = []
        params: list[Any] = []
        for name, value in (
            ("partial_failure", partial_failure),
            ("degraded", degraded),
            ("pending_writeback", pending_writeback),
        ):
            if value is not None:
                assignments.append(f"{name} = ?")
                params.append(int(value))
        if assignments:
            assignments.append("updated_at = ?")
            params.append(_now())
            params.append(batch_ref)
            cursor = self._conn.execute(
                f"UPDATE batches SET {', '.join(assignments)} WHERE batch_ref = ?", params
            )
            if cursor.rowcount == 0:
                raise KeyError(f"批次不存在：{batch_ref}")
        record = self.get(batch_ref)
        assert record is not None
        return record

    def list_all(self) -> list[BatchRecord]:
        rows = self._conn.execute("SELECT * FROM batches ORDER BY period, ward_code").fetchall()
        return [_batch_from_row(row) for row in rows]


# ---------------------------------------------------------------------------
# VerdictRepository
# ---------------------------------------------------------------------------


class VerdictRepository:
    """判定行存取。同一批次重跑 = ``replace_for_batch`` 整体替换（先删后插，同事务）。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def replace_for_batch(self, batch_ref: str, rows: Sequence[VerdictRow]) -> int:
        """整批替换判定行，返回落库行数。调用方负责 commit（批次级原子性）。"""
        now = _now()
        params = [verdict_to_insert_params(row, batch_ref, now) for row in rows]
        columns = ", ".join(_VERDICTS_COLUMNS[1:])  # 去掉自增 id
        placeholders = ", ".join("?" * len(_VERDICTS_COLUMNS[1:]))
        with self._conn:
            self._conn.execute("DELETE FROM verdicts WHERE batch_ref = ?", (batch_ref,))
            if params:
                self._conn.executemany(
                    f"INSERT INTO verdicts ({columns}) VALUES ({placeholders})", params
                )
        return len(params)

    def list_for_batch(self, batch_ref: str) -> list[VerdictRow]:
        """读回判定行并逐字段重建 VerdictRow（缓存命中后的结论比对走这里）。"""
        rows = self._conn.execute(
            "SELECT * FROM verdicts WHERE batch_ref = ? ORDER BY clause_code, ward_code, staff_id, day",
            (batch_ref,),
        ).fetchall()
        return [row_to_verdict(row) for row in rows]

    def count_for_batch(self, batch_ref: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM verdicts WHERE batch_ref = ?", (batch_ref,)
        ).fetchone()
        return int(row["n"])


# ---------------------------------------------------------------------------
# AuditRepository（INSERT-only）
# ---------------------------------------------------------------------------


class AuditRepository:
    """审计仓储——**只增不改**。

    本类刻意不提供任何 update / delete / modify 方法；更正语义 =
    :meth:`correct` 追加一条新行并以 ``prev_audit_id`` 引用原行，原行永远在。
    数据库层触发器（db.py ``audit_no_update`` / ``audit_no_delete``）兜底：
    绕过本类直接写 UPDATE/DELETE SQL 也会被 SQLite 拒绝。
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def append(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        batch_ref: str = "",
        actor: str = "",
        prev_audit_id: Optional[int] = None,
    ) -> int:
        """追加一条审计行，返回 ``audit_id``。不 commit（调用方控制事务）。"""
        if not event_type or not str(event_type).strip():
            raise ValueError("event_type 不得为空")
        cursor = self._conn.execute(
            "INSERT INTO audit (batch_ref, event_type, actor, payload_json, prev_audit_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                batch_ref,
                event_type,
                actor,
                json.dumps(dict(payload), ensure_ascii=False, sort_keys=True),
                prev_audit_id,
                _now(),
            ),
        )
        return int(cursor.lastrowid)

    def correct(
        self,
        original_audit_id: int,
        event_type: str,
        payload: Mapping[str, Any],
        actor: str = "",
    ) -> int:
        """更正：新行引用原行 ``audit_id``（原行不动、不删）。返回新行 ``audit_id``。"""
        original = self._conn.execute(
            "SELECT audit_id FROM audit WHERE audit_id = ?", (original_audit_id,)
        ).fetchone()
        if original is None:
            raise KeyError(f"被更正的审计行不存在：{original_audit_id}")
        return self.append(
            event_type, payload, batch_ref="", actor=actor, prev_audit_id=original_audit_id
        )

    def get(self, audit_id: int) -> Optional[AuditRecord]:
        row = self._conn.execute(
            "SELECT * FROM audit WHERE audit_id = ?", (audit_id,)
        ).fetchone()
        return _audit_from_row(row) if row is not None else None

    def list_for_batch(self, batch_ref: str) -> list[AuditRecord]:
        rows = self._conn.execute(
            "SELECT * FROM audit WHERE batch_ref = ? ORDER BY audit_id", (batch_ref,)
        ).fetchall()
        return [_audit_from_row(row) for row in rows]

    def list_all(self) -> list[AuditRecord]:
        rows = self._conn.execute("SELECT * FROM audit ORDER BY audit_id").fetchall()
        return [_audit_from_row(row) for row in rows]

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) AS n FROM audit").fetchone()
        return int(row["n"])


def _audit_from_row(row: sqlite3.Row) -> AuditRecord:
    return AuditRecord(
        audit_id=int(row["audit_id"]),
        batch_ref=row["batch_ref"],
        event_type=row["event_type"],
        actor=row["actor"],
        payload=json.loads(row["payload_json"]),
        prev_audit_id=None if row["prev_audit_id"] is None else int(row["prev_audit_id"]),
        created_at=row["created_at"],
    )


# ---------------------------------------------------------------------------
# CacheRepository
# ---------------------------------------------------------------------------


class CacheRepository:
    """增量缓存键登记。键的计算在 :mod:`core_system_check.store.cache`。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def lookup(self, cache_key: str) -> Optional[CacheEntry]:
        row = self._conn.execute(
            "SELECT * FROM cache WHERE cache_key = ?", (cache_key,)
        ).fetchone()
        if row is None:
            return None
        return CacheEntry(
            cache_key=row["cache_key"],
            batch_ref=row["batch_ref"],
            content_digest=row["content_digest"],
            created_at=row["created_at"],
        )

    def mark_cached(self, cache_key: str, batch_ref: str, content_digest: str) -> None:
        """登记缓存键（同键重复登记 = 刷新批次指向与时间，幂等）。"""
        self._conn.execute(
            "INSERT INTO cache (cache_key, batch_ref, content_digest, created_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(cache_key) DO UPDATE SET"
            " batch_ref = excluded.batch_ref,"
            " content_digest = excluded.content_digest,"
            " created_at = excluded.created_at",
            (cache_key, batch_ref, content_digest, _now()),
        )

    def list_for_batch(self, batch_ref: str) -> list[CacheEntry]:
        rows = self._conn.execute(
            "SELECT * FROM cache WHERE batch_ref = ? ORDER BY cache_key", (batch_ref,)
        ).fetchall()
        return [
            CacheEntry(
                cache_key=row["cache_key"],
                batch_ref=row["batch_ref"],
                content_digest=row["content_digest"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def delete_for_batch(self, batch_ref: str) -> int:
        """删除一个批次的全部缓存键（月度归档清理用；缓存表非只增，可删）。"""
        cursor = self._conn.execute("DELETE FROM cache WHERE batch_ref = ?", (batch_ref,))
        return int(cursor.rowcount or 0)


# ---------------------------------------------------------------------------
# ConfirmationRepository
# ---------------------------------------------------------------------------


class ConfirmationRepository:
    """确认记录登记（科主任确认动作）。

    任务 43–46 的有限扩展（不改变既有接口行为）：

    * :meth:`add` 仍按判定行登记（委托 :meth:`add_record`）；
    * :meth:`add_record` 按**显式字段**登记——确认对象不必是判定行
      （季度汇总的确认闸以汇总载荷快照哈希登记，见 workflow/rollup.py）；
    * :meth:`latest_natural` 自然键查询对 ``day`` 做 NULL 安全比较
      （``day IS ?``；拒判行可能归不到日，``day = NULL`` 永不匹配）；
    * :meth:`withdraw` / :meth:`withdraw_all_for_batch` 撤回：删除当前确认
      记录并**返回被撤记录**供调用方落审计。confirmations 表登记的是
      「当前有效确认」，撤回痕迹由审计链（只增不改）承载，事实不丢。
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def add(
        self,
        row: VerdictRow,
        batch_ref: str,
        confirmed_by: str,
        confirmed_at: Optional[str] = None,
    ) -> ConfirmationRecord:
        """登记一次确认：判定行自然键 + 确认人 + 确认时点 + 行快照哈希。"""
        day_text = None if row.day is None else row.day.isoformat()
        snapshot = verdict_snapshot_hash(row)
        return self.add_record(
            batch_ref,
            row.clause_code,
            row.ward_code,
            row.staff_id,
            day_text,
            confirmed_by,
            snapshot,
            confirmed_at,
        )

    def add_record(
        self,
        batch_ref: str,
        clause_code: str,
        ward_code: str,
        staff_id: str,
        day: Optional[str],
        confirmed_by: str,
        snapshot_hash: str,
        confirmed_at: Optional[str] = None,
    ) -> ConfirmationRecord:
        """按显式字段登记一次确认（快照哈希由调用方计算并传入）。"""
        if not confirmed_by or not str(confirmed_by).strip():
            raise ValueError("confirmed_by 不得为空（确认必须落到人）")
        if not snapshot_hash or not str(snapshot_hash).strip():
            raise ValueError("snapshot_hash 不得为空（确认必须锁定内容快照）")
        stamp = confirmed_at or _now()
        cursor = self._conn.execute(
            "INSERT INTO confirmations (batch_ref, clause_code, ward_code, staff_id, day,"
            " confirmed_by, confirmed_at, snapshot_hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                batch_ref,
                clause_code,
                ward_code,
                staff_id,
                day,
                confirmed_by,
                stamp,
                snapshot_hash,
            ),
        )
        return ConfirmationRecord(
            id=int(cursor.lastrowid),
            batch_ref=batch_ref,
            clause_code=clause_code,
            ward_code=ward_code,
            staff_id=staff_id,
            # day 忠实于存储值（None 保持 None）：与 latest_natural 读回一致。
            day=day,
            confirmed_by=confirmed_by,
            confirmed_at=stamp,
            snapshot_hash=snapshot_hash,
        )

    def latest_for(
        self, batch_ref: str, clause_code: str, ward_code: str, staff_id: str, day: str
    ) -> Optional[ConfirmationRecord]:
        row = self._conn.execute(
            "SELECT * FROM confirmations WHERE batch_ref = ? AND clause_code = ?"
            " AND ward_code = ? AND staff_id = ? AND day = ? ORDER BY id DESC LIMIT 1",
            (batch_ref, clause_code, ward_code, staff_id, day),
        ).fetchone()
        if row is None:
            return None
        return _confirmation_from_row(row)

    def latest_natural(
        self, batch_ref: str, clause_code: str, ward_code: str, staff_id: str, day: Optional[str]
    ) -> Optional[ConfirmationRecord]:
        """自然键最新确认；``day`` 用 NULL 安全比较（``day IS ?``）。"""
        row = self._conn.execute(
            "SELECT * FROM confirmations WHERE batch_ref = ? AND clause_code = ?"
            " AND ward_code = ? AND staff_id = ? AND day IS ? ORDER BY id DESC LIMIT 1",
            (batch_ref, clause_code, ward_code, staff_id, day),
        ).fetchone()
        if row is None:
            return None
        return _confirmation_from_row(row)

    def list_for_batch(self, batch_ref: str) -> list[ConfirmationRecord]:
        rows = self._conn.execute(
            "SELECT * FROM confirmations WHERE batch_ref = ? ORDER BY id", (batch_ref,)
        ).fetchall()
        return [_confirmation_from_row(row) for row in rows]

    def withdraw(
        self, batch_ref: str, clause_code: str, ward_code: str, staff_id: str, day: Optional[str]
    ) -> Optional[ConfirmationRecord]:
        """撤回自然键的最新一条确认：删除记录并返回被撤记录（供落审计）。

        无确认记录时返回 None（是否构成错误由 workflow 侧判定）。
        """
        record = self.latest_natural(batch_ref, clause_code, ward_code, staff_id, day)
        if record is None:
            return None
        self._conn.execute("DELETE FROM confirmations WHERE id = ?", (record.id,))
        return record

    def withdraw_all_for_batch(self, batch_ref: str) -> list[ConfirmationRecord]:
        """批次级撤回：删除该批次全部确认记录，按登记序返回被撤记录。"""
        records = [
            _confirmation_from_row(row)
            for row in self._conn.execute(
                "SELECT * FROM confirmations WHERE batch_ref = ? ORDER BY id", (batch_ref,)
            ).fetchall()
        ]
        if records:
            self._conn.execute("DELETE FROM confirmations WHERE batch_ref = ?", (batch_ref,))
        return records


def _confirmation_from_row(row: sqlite3.Row) -> ConfirmationRecord:
    return ConfirmationRecord(
        id=int(row["id"]),
        batch_ref=row["batch_ref"],
        clause_code=row["clause_code"],
        ward_code=row["ward_code"],
        staff_id=row["staff_id"],
        day=row["day"],
        confirmed_by=row["confirmed_by"],
        confirmed_at=row["confirmed_at"],
        snapshot_hash=row["snapshot_hash"],
    )


# ---------------------------------------------------------------------------
# RollupRepository
# ---------------------------------------------------------------------------


class RollupRepository:
    """汇总载荷存取。同 (期间, 规则集版本) 重算 = 覆盖（幂等，spec.md §5）。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def put(self, period: str, rule_set_version: str, payload: Mapping[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO rollups (period, rule_set_version, payload_json, updated_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(period, rule_set_version) DO UPDATE SET"
            " payload_json = excluded.payload_json, updated_at = excluded.updated_at",
            (period, rule_set_version, json.dumps(dict(payload), ensure_ascii=False, sort_keys=True), _now()),
        )

    def get(self, period: str, rule_set_version: str) -> Optional[dict]:
        row = self._conn.execute(
            "SELECT payload_json FROM rollups WHERE period = ? AND rule_set_version = ?",
            (period, rule_set_version),
        ).fetchone()
        return json.loads(row["payload_json"]) if row is not None else None

    def list_all(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM rollups ORDER BY period, rule_set_version"
        ).fetchall()
        return [
            {"period": row["period"], "rule_set_version": row["rule_set_version"],
             "updated_at": row["updated_at"], **json.loads(row["payload_json"])}
            for row in rows
        ]
