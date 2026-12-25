# -*- coding: utf-8 -*-
"""界面接线中枢（任务 13/47/48/50/51）：Workbench + 工作线程任务。

``ui/__init__.py`` 的纪律是「界面只读判定行、只写确认动作」。本模块是界面侧
消费业务 API 的**唯一入口**，把 store / engine / adapters / workflow / reporting
的只读接口接到主窗口上：

* :class:`Workbench` —— 主线程持有的状态库门面：批次列表、判定行、
  :class:`~core_system_check.reporting.ledger.VerdictLedger`、条款达成率、
  确认闸、写回、待写回队列、降级状态、趋势序列；
* :class:`BatchJob` / :class:`WritebackJob` —— QThread 工作线程任务
  （跑批与写回**不阻塞界面线程**，信号回主线程；任务 48 步骤 1）；
* :data:`STATE_BADGE_TOKENS` —— 批次 6 态 → 语义四色令牌映射
  （批次队列状态徽标，任务 13 步骤 1）。

线程与连接纪律：SQLite 连接不能跨线程共用（``check_same_thread`` 默认值），
工作线程任务在 ``run()`` 内**自开连接**（WAL 模式读不堵写），经 ``conn=``
参数注入业务方法；主线程路径（测试 / 同步入口）缺省用 Workbench 自己的连接。

样式纪律：本模块不 import Qt 控件（只 import QtCore 的线程与信号），
不出现裸色值 / emoji / 裸几何字面量（与 ui/ 其余源码同口径，cf_ui_ref --audit 扫描）。
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence

from PySide6.QtCore import QThread, Signal

from core_system_check.adapters.file_drop import read_duty_slots, read_inbox, read_records
from core_system_check.engine.gold_bridge import ConversionRejection
from core_system_check.engine.pipeline import PipelineResult, run_records
from core_system_check.engine.verdicts import (
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
    VerdictRow,
    compliance_by_clause,
)
from core_system_check.errors import IngestError
from core_system_check.reporting.ledger import VerdictLedger
from core_system_check.store.db import open_db
from core_system_check.store.repo import (
    STATE_CLOSED,
    STATE_PENDING_CONFIRM,
    STATE_PENDING_FETCH,
    STATE_PENDING_JUDGE,
    STATE_RECTIFYING,
    STATE_SUBMITTED,
    BatchRecord,
    BatchRepository,
    VerdictRepository,
    batch_ref_of,
)
from core_system_check.workflow.audit import EVENT_VERDICT_ROW, AuditChain
from core_system_check.workflow.confirm import (
    CONFIRM_MISSING,
    CONFIRM_STALE,
    CONFIRM_VALID,
    confirmation_state,
    require_confirmed,
)
from core_system_check.workflow.errors import (
    E_STATE_TRANSITION_REJECTED,
    WorkflowError,
)
from core_system_check.workflow.states import (
    ACTION_FETCH_DONE,
    ACTION_JUDGE_DONE,
    VERDICT_FROZEN_STATES,
    BatchStateMachine,
)
from core_system_check.workflow.writeback import (
    QcLedgerClient,
    WritebackOutcome,
    pending_writeback_count,
    writeback_batch,
)

PRODUCT_ROOT = pathlib.Path(__file__).resolve().parents[3]
#: 缺省状态库（与 cli.py 的 out/check_state.db 同一落点：单文件免运维）。
DEFAULT_DB_PATH = PRODUCT_ROOT / "out" / "check_state.db"
#: 缺省投递目录（inbox/{病区}/{期间}/）。
DEFAULT_INBOX_DIR = PRODUCT_ROOT / "inbox"
#: 缺省示例数据（tests/samples 种子；桌面首启「载入示例批次」消费）。
DEFAULT_SAMPLES_DIR = PRODUCT_ROOT / "tests" / "samples"
#: 缺省降级状态文件（gold/revision.py 的 DemotionSwitch 数据侧）。
DEFAULTDEMOTION_STATE_PATH = PRODUCT_ROOT / "data" / "demotion_state.json"

#: 确认人缺省名（确认必须落到人；界面经办角色名，可经参数覆盖）。
DEFAULT_OPERATOR = "质控员"

# ---------------------------------------------------------------------------
# 批次 6 态 → 语义四色（docs/DESIGN.md §2：颜色不单独承载含义，徽标同时给文字）
# ---------------------------------------------------------------------------

#: 状态 → 语义令牌键（pass/fail/manual/info 四态之一）。
#: 口径：流程进行中（待取数/待判定/整改中）= info / manual（等人工），
#: 待科室确认 = manual（等科主任确认），已提交/已闭环 = pass（完成）。
STATE_BADGE_TOKENS: dict[str, str] = {
    STATE_PENDING_FETCH: "info",
    STATE_PENDING_JUDGE: "info",
    STATE_PENDING_CONFIRM: "manual",
    STATE_SUBMITTED: "pass",
    STATE_RECTIFYING: "manual",
    STATE_CLOSED: "pass",
}

#: 确认状态三取值 → 展示文本（任务 50：确认/撤回改变行状态徽标）。
CONFIRM_STATE_LABELS = {
    CONFIRM_VALID: "已确认",
    CONFIRM_MISSING: "未确认",
    CONFIRM_STALE: "快照失效",
}


# ---------------------------------------------------------------------------
# 数据载体
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BatchMetrics:
    """一个批次的顶部数值（任务 13 步骤 3：数字可追溯到真实判定行）。

    达成率口径与 :func:`core_system_check.engine.verdicts.compliance_by_clause`
    一致：**分母只计已判定**（达标 + 不达标），待人工与本期豁免单列。
    """

    batch_ref: str
    state: str
    total_rows: int = 0
    passed: int = 0
    failed: int = 0
    pending_manual: int = 0
    exempt: int = 0
    decided: int = 0
    #: 达成率 0..1；``decided == 0`` 时为 None（界面显示 ``--``，不伪装成 0%）。
    rate: Optional[float] = None
    degraded: bool = False
    partial_failure: bool = False
    pending_writeback: bool = False

    @property
    def rate_text(self) -> str:
        return "--" if self.rate is None else f"{self.rate * 100:.0f}%"


@dataclass
class BatchRunReport:
    """一次跑批的完整报告（工作线程 → 主线程信号载荷）。"""

    batch_ref: str
    ward_code: str
    period: str
    rule_set_version: str
    state: str
    verdict_rows: int = 0
    decided: int = 0
    pending_manual: int = 0
    degraded: bool = False
    degradation_notes: list[str] = field(default_factory=list)
    parse_error_lines: int = 0
    rejected_rows: int = 0
    message: str = ""


# ---------------------------------------------------------------------------
# Workbench：主线程状态库门面
# ---------------------------------------------------------------------------


def _ward_of(records: Sequence, slots: Sequence) -> str:
    """批次病区：取首条有病区编码的记录 / 排班（与 cli.py 同口径）。"""
    for record in records:
        if record.ward_code:
            return record.ward_code
    for slot in slots:
        if slot.ward_code:
            return slot.ward_code
    return ""


def _period_of(records: Sequence, slots: Sequence) -> str:
    """批次期间：取首条记录 / 排班的年月（``YYYY-MM``，与 cli.py 同口径）。"""
    for record in records:
        return record.occurred_at.strftime("%Y-%m")
    for slot in slots:
        return slot.day.strftime("%Y-%m")
    return ""


def default_draft_provider(rows):
    """生产接线（主代理集成）：整改草稿提供者默认实现。

    委托 :func:`reporting.drafts.drafts_as_payload`（与 CLI ``replay`` 共用同一适配层），
    满足 workflow/writeback.py 的 ``DraftProvider`` 契约。调用方经 ``send_kwargs``
    显式传入 draft_provider 时以调用方为准。
    """
    from core_system_check.reporting.drafts import drafts_as_payload

    return drafts_as_payload(rows)


class Workbench:
    """界面侧业务门面：批次 / 判定行 / 确认闸 / 写回 / 趋势 / 降级状态。

    参数均缺省自 :data:`DEFAULT_DB_PATH` 等常量（桌面入口直接 ``Workbench()``；
    测试注入 tmp_path）。``semantic_judge`` 是语义通道依赖注入位
    （:func:`engine.pipeline.run_records` 同签名）：未配置时 CS-R14 全待人工、
    批次按降级批口径打标（spec §9），**不产出任何自动结论**。
    """

    def __init__(
        self,
        db_path: str | pathlib.Path | None = None,
        *,
        inbox_dir: str | pathlib.Path | None = None,
        samples_dir: str | pathlib.Path | None = None,
        demotion_state_path: str | pathlib.Path | None = None,
        semantic_judge=None,
    ) -> None:
        self._db_path = pathlib.Path(db_path) if db_path else DEFAULT_DB_PATH
        self._inbox_dir = pathlib.Path(inbox_dir) if inbox_dir else DEFAULT_INBOX_DIR
        self._samples_dir = pathlib.Path(samples_dir) if samples_dir else DEFAULT_SAMPLES_DIR
        self._semantic_judge = semantic_judge
        self._conn = open_db(self._db_path)
        # 降级状态数据侧（gold/revision.py 的 DemotionSwitch 只读消费）
        from core_system_check.gold.revision import DemotionSwitch

        self._demotion = DemotionSwitch(
            demotion_state_path if demotion_state_path else DEFAULTDEMOTION_STATE_PATH
        )

    # -- 基础访问 -----------------------------------------------------------

    @property
    def db_path(self) -> pathlib.Path:
        return self._db_path

    @property
    def inbox_dir(self) -> pathlib.Path:
        return self._inbox_dir

    @property
    def samples_dir(self) -> pathlib.Path:
        return self._samples_dir

    @property
    def conn(self):
        """主线程 SQLite 连接（工作线程任务自开连接，不经这里）。"""
        return self._conn

    def list_batches(self) -> list[BatchRecord]:
        return BatchRepository(self._conn).list_all()

    def get_batch(self, batch_ref: str) -> Optional[BatchRecord]:
        return BatchRepository(self._conn).get(batch_ref)

    def verdict_rows(self, batch_ref: str, *, conn=None) -> list[VerdictRow]:
        return VerdictRepository(conn or self._conn).list_for_batch(batch_ref)

    def ledger_for(self, batch_ref: str) -> VerdictLedger:
        """判定表数据模型：真实判定行 → :class:`VerdictLedger`（任务 13 步骤 2）。"""
        return VerdictLedger(self.verdict_rows(batch_ref))

    def metrics_for(self, batch_ref: str) -> BatchMetrics:
        """批次顶部数值（达成率 / 待人工 / 标记位），从判定行实算。"""
        record = BatchRepository(self._conn).get(batch_ref)
        if record is None:
            raise WorkflowError("E_BATCH_NOT_FOUND", f"batch_ref={batch_ref}")
        rows = self.verdict_rows(batch_ref)
        clauses = compliance_by_clause(rows)
        passed = sum(stat[VERDICT_PASS] for stat in clauses.values())
        failed = sum(stat[VERDICT_FAIL] for stat in clauses.values())
        pending = sum(stat[VERDICT_PENDING] for stat in clauses.values())
        exempt = sum(stat[VERDICT_EXEMPT] for stat in clauses.values())
        decided = passed + failed
        return BatchMetrics(
            batch_ref=batch_ref,
            state=record.state,
            total_rows=len(rows),
            passed=passed,
            failed=failed,
            pending_manual=pending,
            exempt=exempt,
            decided=decided,
            rate=(passed / decided) if decided else None,
            degraded=record.degraded,
            partial_failure=record.partial_failure,
            pending_writeback=record.pending_writeback,
        )

    def confirmation_states_for(self, batch_ref: str, rows: Sequence[VerdictRow]) -> list[str]:
        """逐行确认状态（valid/missing/stale → 展示文本由界面映射）。"""
        return [
            confirmation_state(self._conn, batch_ref, row) for row in rows
        ]

    def check_confirmed(self, batch_ref: str, *, conn=None) -> list:
        """写回前置检查闸（界面侧预检；服务端在 writeback_batch 内再强制一次）。

        缺确认 → ``E_WRITEBACK_UNCONFIRMED``（403 语义，「该判定尚未确认」）；
        快照失效 → ``E_CONFIRM_SNAPSHOT_STALE``。
        """
        return require_confirmed(conn or self._conn, batch_ref)

    def confirm_rows(
        self,
        batch_ref: str,
        rows: Sequence[VerdictRow],
        *,
        operator: str = DEFAULT_OPERATOR,
        conn=None,
    ) -> list:
        """逐条确认（批量 = 对选中行循环 :func:`workflow.confirm.confirm_row`）。

        确认闸服务端强制：批次必须处于「待科室确认」态，否则
        ``E_STATE_TRANSITION_REJECTED``（不默默接受）。每条确认留审计。
        """
        from core_system_check.workflow.confirm import confirm_row

        target = conn or self._conn
        records = []
        for row in rows:
            records.append(confirm_row(target, batch_ref, row, operator))
        target.commit()
        return records

    def withdraw_row(self, batch_ref: str, row: VerdictRow, *, actor: str = DEFAULT_OPERATOR, conn=None):
        """逐条撤回（留审计；无确认记录 → ``E_CONFIRMATION_NOT_FOUND``）。"""
        from core_system_check.workflow.confirm import withdraw_row as _withdraw

        target = conn or self._conn
        record = _withdraw(target, batch_ref, row, actor)
        target.commit()
        return record

    def withdraw_batch(self, batch_ref: str, *, actor: str = DEFAULT_OPERATOR, conn=None) -> BatchRecord:
        """批次级撤回：撤掉全部确认 + 状态机回到「待判定」（留审计）。"""
        from core_system_check.workflow.confirm import withdraw_batch as _withdraw_batch

        target = conn or self._conn
        record = _withdraw_batch(target, batch_ref, actor)
        target.commit()
        return record

    def writeback(
        self,
        batch_ref: str,
        *,
        client: Optional[QcLedgerClient] = None,
        actor: str = DEFAULT_OPERATOR,
        conn=None,
        sleep: Callable[[float], None] | None = None,
        **send_kwargs,
    ) -> WritebackOutcome:
        """写回质控台账（**界面不绕过确认直接写回**）。

        前置确认闸在 :func:`workflow.writeback.writeback_batch` 内服务端强制：
        缺确认 → ``E_WRITEBACK_UNCONFIRMED``（403 语义，「该判定尚未确认」）；
        降级批 → ``E_WRITEBACK_DEGRADED_BLOCKED``；凭据位未配置 →
        ``E_WRITEBACK_NOT_CONFIGURED``（不发任何请求）。
        """
        target = conn or self._conn
        send_client = client if client is not None else QcLedgerClient()
        kwargs: dict = {"client": send_client, "actor": actor}
        if sleep is not None:
            kwargs["sleep"] = sleep
        kwargs.update(send_kwargs)
        # 生产接线（主代理集成）：写回 body 的 rectification_drafts 默认由
        # reporting/drafts.generate_drafts 供给（调用方显式传入时以其为准）。
        kwargs.setdefault("draft_provider", default_draft_provider)
        return writeback_batch(target, batch_ref, **kwargs)

    def pending_writeback_count(self, *, conn=None) -> int:
        """待写回批次数（托盘徽标计数，任务 48/50）。"""
        return pending_writeback_count(conn or self._conn)

    def pending_writeback_batches(self) -> list[dict]:
        """待写回列表：批次 + 最近一次写回失败的原因（错误码 + 处置提示）。"""
        from core_system_check import errors as error_registry

        out: list[dict] = []
        audit = AuditChain(self._conn)
        for record in self.list_batches():
            if not record.pending_writeback:
                continue
            detail = ""
            code = ""
            for item in reversed(audit.chain(record.batch_ref)):
                if item.event_type == "writeback_failed":
                    code = str(item.payload.get("error_code", ""))
                    detail = str(item.payload.get("detail", ""))
                    break
            try:
                action_text = error_registry.action(code) if code else ""
            except KeyError:
                action_text = ""
            out.append(
                {
                    "batch_ref": record.batch_ref,
                    "ward_code": record.ward_code,
                    "period": record.period,
                    "state": record.state,
                    "error_code": code,
                    "detail": detail,
                    "action": action_text,
                }
            )
        return out

    def demotion_state(self):
        """降级开关数据侧状态（consecutive_failures / semantic_clause_mode / ...）。"""
        return self._demotion.load()

    # -- 趋势（任务 47：按批次期数的条款达成率） ------------------------------

    def trend_periods(self) -> list[str]:
        """有判定行的批次期间（去重升序）。"""
        periods = {record.period for record in self.list_batches() if record.period}
        return sorted(periods)

    def trend_clause_codes(self) -> list[str]:
        """全部批次里出现过的可判定条款码（趋势下拉选项）。"""
        codes: set[str] = set()
        for record in self.list_batches():
            for row in self.verdict_rows(record.batch_ref):
                if row.clause_code:
                    codes.add(row.clause_code)
        return sorted(codes)

    def trend_series(self, clause_code: str) -> list[tuple[str, Optional[float]]]:
        """一个条款的达成率趋势：``[(期间, 达成率|None), ...]``（按期间升序）。

        同期间多病区批次合并计算；该期间无已判定行时达成率为 ``None``
        （界面不画点，不伪装成 0%）。
        """
        by_period: dict[str, list[VerdictRow]] = {}
        for record in self.list_batches():
            for row in self.verdict_rows(record.batch_ref):
                if row.clause_code == clause_code:
                    by_period.setdefault(record.period, []).append(row)
        series: list[tuple[str, Optional[float]]] = []
        for period in sorted(by_period):
            stats = compliance_by_clause(by_period[period])
            stat = stats.get(clause_code)
            rate = stat["rate"] if stat and stat["decided"] else None
            series.append((period, rate))
        return series

    # -- 跑批（同步入口；异步经 BatchJob） ------------------------------------

    def run_inbox_batch(
        self,
        ward_code: str,
        period: str,
        *,
        conn=None,
        progress: Optional[Callable[[str, int, int], None]] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> BatchRunReport:
        """投递目录跑批：read_inbox → run_records → 落库 → 状态机推进。

        不阻塞界面线程的用法：经 :class:`BatchJob`（QThread）调用本方法，
        ``conn`` 注入工作线程自开的连接。
        """
        target = conn or self._conn
        _emit(progress, "读取投递目录", 0, 3)
        inbox = read_inbox(self._inbox_dir, ward_code, period)
        _emit(log, f"投递目录读取完成：{len(inbox.files)} 个文件、{len(inbox.records)} 条记录")
        records, record_rejects = self._attribute(inbox.records)
        _emit(progress, "跑判定流水线", 1, 3)
        result = run_records(
            records,
            inbox.duty_slots,
            ward_code=ward_code,
            period=period,
            semantic_judge=self._semantic_judge,
            source_file=",".join(inbox.files),
            record_rejects=record_rejects,
        )
        _emit(
            log,
            f"判定完成：{len(result.verdict_rows)} 行"
            f"（拒判 {len(result.rejections)}）｜规则集 {result.rule_set_version}",
        )
        report = self._persist(
            target,
            ward_code,
            period,
            result,
            parse_error_lines=inbox.failed_lines,
            progress=progress,
            log=log,
        )
        return report

    def run_sample_batch(
        self,
        *,
        conn=None,
        progress: Optional[Callable[[str, int, int], None]] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> BatchRunReport:
        """示例批次（首屏有数据的真实工作台，任务 13 步骤 4）。

        对 ``tests/samples/`` 种子数据跑 read_records + read_duty_slots +
        run_records + 落库；病区 / 期间从记录推导（与 cli.py 同口径）。
        """
        target = conn or self._conn
        _emit(progress, "读取示例数据", 0, 3)
        sample_csv = self._samples_dir / "ward_round_export.csv"
        roster_csv = self._samples_dir / "ward_duty_roster.csv"
        if not sample_csv.exists():
            raise IngestError("E_FILE_NOT_FOUND", f"示例数据缺失：{sample_csv}")
        parsed = read_records(sample_csv)
        slots = []
        roster_errors = []
        if roster_csv.exists():
            slots, roster_errors, _encoding = read_duty_slots(roster_csv)
        _emit(log, f"示例数据读取：{len(parsed.records)} 条记录、{len(slots)} 条排班")
        records, record_rejects = self._attribute(parsed.records)
        errors = list(parsed.errors) + list(roster_errors)
        _emit(progress, "跑判定流水线", 1, 3)
        result = run_records(
            records,
            slots,
            ward_code=_ward_of(records, slots),
            period=_period_of(records, slots),
            semantic_judge=self._semantic_judge,
            source_file=str(sample_csv),
            record_rejects=record_rejects,
        )
        _emit(
            log,
            f"判定完成：{len(result.verdict_rows)} 行｜规则集 {result.rule_set_version}",
        )
        return self._persist(
            target,
            result.context.ward_code if result.context else "",
            result.context.period if result.context else "",
            result,
            parse_error_lines=len(errors),
            progress=progress,
            log=log,
        )

    @staticmethod
    def _attribute(records: Sequence) -> tuple[list, list[ConversionRejection]]:
        """记录类型缺失 → 拒判进清单（与 cli.py 同纪律：不猜、不静默丢）。"""
        kept: list = []
        rejects: list[ConversionRejection] = []
        for record in records:
            if not (record.record_type or "").strip():
                rejects.append(
                    ConversionRejection(
                        raw={
                            "record_id": record.record_id,
                            "ward_code": record.ward_code,
                            "staff_id": record.staff_id,
                            "staff_name": record.staff_name,
                            "text": record.text,
                        },
                        reason_code="E_RECORD_UNATTRIBUTABLE",
                        detail="记录类型为空且无法回填，无法归类判定条款",
                        source_line=record.source_line,
                        record_id=record.record_id,
                    )
                )
                continue
            kept.append(record)
        return kept, rejects

    def _persist(
        self,
        conn,
        ward_code: str,
        period: str,
        result: PipelineResult,
        *,
        parse_error_lines: int = 0,
        progress: Optional[Callable[[str, int, int], None]] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> BatchRunReport:
        """判定行落库 + 状态机推进（待取数 → 待判定 → 待科室确认）+ 审计。

        冻结态（已提交 / 整改中 / 已闭环）拒绝重跑——「已提交后再改结论」非法
        （workflow/states.py）；重跑须走口径版本变化 → 新批次。
        """
        _emit(progress, "落库与状态推进", 2, 3)
        repo = BatchRepository(conn)
        existing = (
            repo.get(batch_ref_of(ward_code, period, result.rule_set_version))
            if ward_code and period
            else None
        )
        if existing is not None and existing.state in VERDICT_FROZEN_STATES:
            raise WorkflowError(
                E_STATE_TRANSITION_REJECTED,
                f"批次「{existing.ward_code} {existing.period}」已是「{existing.state}」："
                "已提交后不得改结论，重跑须走口径版本变化生成新批次",
            )
        batch = repo.get_or_create(
            ward_code, period, result.rule_set_version, state=STATE_PENDING_FETCH
        )
        VerdictRepository(conn).replace_for_batch(batch.batch_ref, result.verdict_rows)
        machine = BatchStateMachine(conn)
        # 状态推进按当前态起步：重启续跑的批次可能已在「待判定」（fetch_done
        # 只允许从「待取数」跃迁，越级推进非法——workflow/states.py 转移表）。
        current_state = repo.get(batch.batch_ref).state
        if current_state == STATE_PENDING_FETCH:
            machine.advance(
                batch.batch_ref, ACTION_FETCH_DONE, actor="ui", detail="取数成功", commit=False
            )
            current_state = STATE_PENDING_JUDGE
        if current_state == STATE_PENDING_JUDGE:
            machine.advance(
                batch.batch_ref, ACTION_JUDGE_DONE, actor="ui", detail="判定完成", commit=False
            )
        # 「待科室确认」及更后态：只替换判定行，不重复跃迁（冻结态已在上面拒绝）
        if result.degraded or parse_error_lines:
            machine.set_flags(
                batch.batch_ref,
                degraded=bool(result.degraded),
                partial_failure=bool(parse_error_lines),
                actor="ui",
                commit=False,
            )
        AuditChain(conn).record(
            EVENT_VERDICT_ROW,
            {
                "ward_code": ward_code,
                "period": period,
                "rule_set_version": result.rule_set_version,
                "verdict_rows": len(result.verdict_rows),
                "degraded": bool(result.degraded),
                "parse_error_lines": parse_error_lines,
                "rejections": len(result.rejections),
            },
            batch_ref=batch.batch_ref,
            actor="ui",
        )
        conn.commit()
        _emit(progress, "完成", 3, 3)
        clauses = result.compliance
        decided = sum(stat["decided"] for stat in clauses.values())
        pending = sum(stat[VERDICT_PENDING] for stat in clauses.values())
        message = (
            f"批次 {batch.ward_code} {batch.period} 已落库：{len(result.verdict_rows)} 行判定"
            + ("（降级批：语义通道未配置，CS-R14 全待人工）" if result.degraded else "")
        )
        _emit(log, message)
        return BatchRunReport(
            batch_ref=batch.batch_ref,
            ward_code=batch.ward_code,
            period=batch.period,
            rule_set_version=result.rule_set_version,
            state=STATE_PENDING_CONFIRM,
            verdict_rows=len(result.verdict_rows),
            decided=decided,
            pending_manual=pending,
            degraded=bool(result.degraded),
            degradation_notes=list(result.degradation_notes),
            parse_error_lines=parse_error_lines,
            rejected_rows=len(result.rejections),
            message=message,
        )


def _emit(callback: Optional[Callable], *args) -> None:
    """信号回调安全发射（缺省 None 时静默；测试同步路径不传回调）。"""
    if callback is not None:
        callback(*args)


# ---------------------------------------------------------------------------
# 工作线程任务（QThread；信号回主线程，任务 48 步骤 1）
# ---------------------------------------------------------------------------


class BatchJob(QThread):
    """跑批工作线程：inbox / sample 两种来源，自开 SQLite 连接。

    信号：``progress(stage, done, total)`` / ``log(文本)`` /
    ``succeeded(BatchRunReport)`` / ``failed(错误码, 详情)``。
    """

    progress = Signal(str, int, int)
    log = Signal(str)
    succeeded = Signal(object)
    failed = Signal(str, str)

    def __init__(self, workbench: Workbench, kind: str, *, ward_code: str = "", period: str = "", parent=None) -> None:
        super().__init__(parent)
        self._workbench = workbench
        self._kind = kind
        self._ward_code = ward_code
        self._period = period

    def run(self) -> None:  # noqa: D102 - QThread 入口
        conn = open_db(self._workbench.db_path)
        try:
            if self._kind == "sample":
                report = self._workbench.run_sample_batch(
                    conn=conn, progress=self._emit_progress, log=self._emit_log
                )
            else:
                report = self._workbench.run_inbox_batch(
                    self._ward_code,
                    self._period,
                    conn=conn,
                    progress=self._emit_progress,
                    log=self._emit_log,
                )
            self.succeeded.emit(report)
        except (WorkflowError, IngestError) as exc:
            self.failed.emit(exc.code, exc.detail or str(exc))
        except Exception as exc:  # noqa: BLE001 - 工作线程兜底：炸界面线程不可接受
            self.failed.emit("E_UNEXPECTED", f"{type(exc).__name__}: {exc}")
        finally:
            conn.close()

    def _emit_progress(self, stage: str, done: int, total: int) -> None:
        self.progress.emit(stage, done, total)

    def _emit_log(self, text: str) -> None:
        self.log.emit(text)


class WritebackJob(QThread):
    """写回工作线程：经确认闸与退避策略写回质控台账（任务 50 步骤 2）。

    ``transport`` 注入 httpx transport（生产真实协议边界；测试用 MockTransport，
    属测试数据层替身）。``sleep`` 可注入（测试免真实退避等待）。
    """

    progress = Signal(str, int, int)
    succeeded = Signal(object)  # WritebackOutcome
    failed = Signal(str, str)  # 错误码, 详情
    log = Signal(str)

    def __init__(self, workbench: Workbench, batch_ref: str, *, transport=None, actor: str = DEFAULT_OPERATOR, parent=None) -> None:
        super().__init__(parent)
        self._workbench = workbench
        self._batch_ref = batch_ref
        self._transport = transport
        self._actor = actor

    def run(self) -> None:  # noqa: D102 - QThread 入口
        conn = open_db(self._workbench.db_path)
        try:
            client = QcLedgerClient(transport=self._transport)
            self.log.emit(f"写回批次 {self._batch_ref[:12]}…：经确认闸后发往质控台账")
            self.progress.emit("写回质控台账（经确认闸）", 0, 1)
            outcome = self._workbench.writeback(
                self._batch_ref, client=client, actor=self._actor, conn=conn,
                sleep=lambda _seconds: None,  # 退避由工作线程承担，不睡界面线程
            )
            self.progress.emit("写回结果落库", 1, 1)
            self.succeeded.emit(outcome)
        except (WorkflowError, IngestError) as exc:
            self.failed.emit(exc.code, exc.detail or str(exc))
        except Exception as exc:  # noqa: BLE001 - 工作线程兜底
            self.failed.emit("E_UNEXPECTED", f"{type(exc).__name__}: {exc}")
        finally:
            conn.close()


__all__ = [
    "CONFIRM_STATE_LABELS",
    "STATE_BADGE_TOKENS",
    "BatchJob",
    "BatchMetrics",
    "BatchRunReport",
    "DEFAULT_DB_PATH",
    "DEFAULT_INBOX_DIR",
    "DEFAULT_OPERATOR",
    "DEFAULT_SAMPLES_DIR",
    "Workbench",
    "WritebackJob",
]
