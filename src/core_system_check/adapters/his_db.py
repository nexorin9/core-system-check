"""HIS Oracle 只读视图读（spec §2 ② / §7 ②）。

只读账号 ``his_ro_user`` + ``$HIS_DB_DSN`` / ``$HIS_DB_PASSWORD``（口令与 DSN
从环境变量读，**不入代码、不入仓库、不回显到错误信息**）。两个数据源：

* ``HIS_PKG_DUTY_ROSTER(:ward_code, :period)`` —— 排班槽位 → :class:`DutySlot`
* ``HIS_PKG_OPERATION(:from, :to)`` —— 手术事件 → :class:`OperationEvent`

查询封装可切换（``query_style``）：``callfunc``（DB-API 风格
``cursor.callfunc``）或 ``view``（``SELECT ... FROM 只读视图``）。

三类失败路径（各自独立错误码）：

1. 连不上 —— 网络 / DSN 错 / 监听未起 → ``E_DB_UNREACHABLE``；
   驱动 oracledb 未安装 → ``E_DB_DRIVER_MISSING``（惰性 import，生产路径显式报码）。
2. 无 EXECUTE 权限 —— ORA-00942 / ORA-01031 语义 → ``E_DB_NO_PERMISSION``。
3. 返回字段与期望不符 —— 视图被厂商改名、行键缺 staff_level 等 → ``E_DB_FIELD_MISSING``。

失败时保留上次结果（:class:`~core_system_check.adapters.cache.ResultCache`）。

测试口径：本环境装不上 oracledb 驱动，用注入的 ``connection_factory`` 替身 +
``sys.modules`` 注入假 oracledb 验证——替身只是**测试数据层**，产品代码保留
真实 DB-API 协议边界（callfunc / execute / cursor 形态）。
"""

from __future__ import annotations

import datetime as dt
import pathlib
from typing import Any, Callable, Optional

from core_system_check import config
from core_system_check.adapters.base import (
    KIND_DUTY_SLOTS,
    KIND_OPERATIONS,
    KIND_RECORDS,
    DutySlot,
    FetchResult,
    OperationEvent,
    RowError,
)
from core_system_check.adapters.cache import ResultCache
from core_system_check.adapters.file_drop import parse_time

#: 只读账号（spec §2 ② 固定；非敏感，口令才走环境变量）
HIS_RO_USER = "his_ro_user"

#: 排班视图期望列（小写归一后）。``day`` 兼容 ``duty_date`` 写法。
ROSTER_REQUIRED_COLUMNS = ("staff_id", "is_workday", "staff_level")
ROSTER_DAY_ALIASES = ("day", "duty_date")

#: 手术视图期望列
OPERATION_REQUIRED_COLUMNS = (
    "operation_no",
    "staff_id",
    "started_at",
    "ended_at",
    "is_emergency",
)

#: 连不上语义的 Oracle 错误（监听 / TNS / 网络）
_UNREACHABLE_MARKERS = ("ORA-12541", "ORA-12154", "ORA-12514", "DPY-6005", "DPY-4011")
#: 无权限语义的 Oracle 错误（表或视图不存在 / 权限不足 / 口令失效）
_NO_PERMISSION_MARKERS = ("ORA-00942", "ORA-01031", "ORA-01017", "ORA-28000")


class _DbFailure(Exception):
    """带错误码的数据库失败（detail 已脱敏，不含口令与 DSN 明文）。"""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code} {detail}")


def _rows_to_dicts(column_names: list[str], rows: list[tuple]) -> list[dict[str, Any]]:
    """游标结果 → [{小写列名: 值}]（HIS 视图列名常为大写，归一后再比对）。"""
    keys = [str(name).lower() for name in column_names]
    return [dict(zip(keys, row)) for row in rows]


class HisDbAdapter:
    """HIS Oracle 只读视图适配器（实现 ExecutionAdapter 协议三方法）。"""

    def __init__(
        self,
        connection_factory: Optional[Callable[[], Any]] = None,
        dsn: Optional[str] = None,
        password: Optional[str] = None,
        query_style: str = "callfunc",
        cache_path: Optional[str | pathlib.Path] = None,
    ) -> None:
        if query_style not in ("callfunc", "view"):
            raise ValueError(f"query_style 必须是 callfunc / view，实际 {query_style!r}")
        self._factory = connection_factory
        self._dsn = dsn if dsn is not None else config.his_db_dsn()
        self._password = password if password is not None else config.his_db_password()
        self._query_style = query_style
        self._cache = ResultCache(cache_path)

    # -- 协议方法 ---------------------------------------------------------------

    def fetch_records(self, ward_code: str, period: str) -> FetchResult:
        """HIS 只读视图不提供病区执行记录（记录走 EMR 接口或文件投递）。"""
        return FetchResult(
            kind=KIND_RECORDS,
            errors=[
                RowError(
                    "his_db",
                    0,
                    "E_SOURCE_UNSUPPORTED",
                    "HIS 只读视图不提供执行记录，请改用 EMR 正式接口或文件投递",
                )
            ],
            source_file="his_db",
        )

    def fetch_duty_slots(self, ward_code: str, period: str) -> FetchResult:
        source = f"his_db:HIS_PKG_DUTY_ROSTER({ward_code},{period})"
        try:
            column_names, rows = self._query(
                "HIS_PKG_DUTY_ROSTER",
                "v_his_duty_roster",
                {"ward_code": ward_code, "period": period},
            )
            slots, errors = self._map_roster(_rows_to_dicts(column_names, rows), source)
        except _DbFailure as failure:
            return self._stale_or_empty(KIND_DUTY_SLOTS, ward_code, period, source, [
                RowError(source, 0, failure.code, failure.detail)
            ])
        if errors:
            if slots:
                self._cache.save(KIND_DUTY_SLOTS, ward_code, period, slots)
            return FetchResult(
                kind=KIND_DUTY_SLOTS,
                data=slots,
                errors=errors,
                source_file=source,
                partial_failure=True,
            )
        self._cache.save(KIND_DUTY_SLOTS, ward_code, period, slots)
        return FetchResult(kind=KIND_DUTY_SLOTS, data=slots, errors=[], source_file=source)

    def fetch_operations(self, period_start: dt.datetime, period_end: dt.datetime) -> FetchResult:
        source = f"his_db:HIS_PKG_OPERATION({period_start:%Y-%m-%d},{period_end:%Y-%m-%d})"
        params = {"from": period_start, "to": period_end}
        cache_period = f"{period_start:%Y%m%d}-{period_end:%Y%m%d}"
        try:
            column_names, rows = self._query("HIS_PKG_OPERATION", "v_his_operation", params)
            operations, errors = self._map_operations(_rows_to_dicts(column_names, rows), source)
        except _DbFailure as failure:
            return self._stale_or_empty(KIND_OPERATIONS, "*", cache_period, source, [
                RowError(source, 0, failure.code, failure.detail)
            ])
        if errors:
            if operations:
                self._cache.save(KIND_OPERATIONS, "*", cache_period, operations)
            return FetchResult(
                kind=KIND_OPERATIONS,
                data=operations,
                errors=errors,
                source_file=source,
                partial_failure=True,
            )
        self._cache.save(KIND_OPERATIONS, "*", cache_period, operations)
        return FetchResult(kind=KIND_OPERATIONS, data=operations, errors=[], source_file=source)

    # -- 连接与查询 -------------------------------------------------------------

    def _connect(self):
        """取得连接：注入替身优先；生产路径惰性 import oracledb。"""
        if self._factory is not None:
            try:
                return self._factory()
            except _DbFailure:
                raise
            except Exception as exc:  # 替身/驱动抛出的连接错误按语义归类
                raise self._classify(exc) from exc
        try:
            import oracledb  # 惰性 import：环境无驱动时显式报码，不在 import 期炸
        except ImportError as exc:
            raise _DbFailure(
                "E_DB_DRIVER_MISSING",
                "运行环境未安装 Oracle 驱动 oracledb，生产取数路径不可用"
                "（安装：python -m pip install oracledb）",
            ) from exc
        if not self._dsn or not self._password:
            raise _DbFailure(
                "E_DB_UNREACHABLE", "凭据位未配：HIS_DB_DSN / HIS_DB_PASSWORD 缺失，无法发起连接"
            )
        try:
            return oracledb.connect(user=HIS_RO_USER, password=self._password, dsn=self._dsn)
        except Exception as exc:
            raise self._classify(exc) from exc

    def _classify(self, exc: Exception) -> _DbFailure:
        """把驱动异常归到三类错误码之一；detail 一律脱敏（不回显口令 / DSN）。"""
        raw = str(exc)
        upper = raw.upper()
        detail = config.redact(raw, self._dsn, self._password)
        if any(marker in upper for marker in _NO_PERMISSION_MARKERS):
            return _DbFailure("E_DB_NO_PERMISSION", f"HIS 数据库拒绝访问（无权限或口令失效）：{detail}")
        if any(marker in upper for marker in _UNREACHABLE_MARKERS):
            return _DbFailure("E_DB_UNREACHABLE", f"连不上 HIS 数据库（网络 / DSN 错误）：{detail}")
        return _DbFailure("E_DB_UNREACHABLE", f"HIS 数据库连接 / 查询失败：{detail}")

    def _query(self, package_func: str, view_name: str, params: dict[str, Any]):
        """可切换的查询封装：callfunc（DB-API 风格）或 view（SELECT 只读视图）。"""
        conn = self._connect()
        try:
            cursor = conn.cursor()
            try:
                if self._query_style == "callfunc":
                    column_names, rows = self._callfunc(cursor, package_func, params)
                else:
                    column_names, rows = self._execute_view(cursor, view_name, params)
            except _DbFailure:
                raise
            except Exception as exc:
                # 查询期异常（无 EXECUTE 权限 / 连不上）同样按语义归类
                raise self._classify(exc) from exc
            finally:
                cursor.close()
        finally:
            conn.close()
        return column_names, rows

    @staticmethod
    def _cursor_type():
        """callfunc 的游标类型常量。

        生产路径在 :meth:`_connect` 已确认 oracledb 可导入，这里取真实驱动常量；
        注入替身连接时（测试数据层）驱动可能不存在，退回哨兵值——替身连接按哨兵值校验。
        """
        try:
            import oracledb

            return oracledb.DB_TYPE_CURSOR
        except ImportError:
            return "FAKE-CURSOR-TYPE"

    def _callfunc(self, cursor, package_func: str, params: dict[str, Any]):
        """cursor.callfunc 形态：包函数返回游标，再取列名与行。"""
        cursor_type = self._cursor_type()
        if package_func == "HIS_PKG_DUTY_ROSTER":
            out = cursor.callfunc(
                "HIS_PKG_DUTY_ROSTER", cursor_type, params["ward_code"], params["period"]
            )
        else:
            out = cursor.callfunc(
                "HIS_PKG_OPERATION", cursor_type, params["from"], params["to"]
            )
        try:
            return list(out.column_names), [tuple(row) for row in out.fetchall()]
        finally:
            out.close()

    def _execute_view(self, cursor, view_name: str, params: dict[str, Any]):
        """只读视图形态：SELECT ... WHERE ...（绑定变量，不拼串）。"""
        if view_name == "v_his_duty_roster":
            sql = (
                "SELECT * FROM v_his_duty_roster "
                "WHERE ward_code = :ward_code AND duty_period = :period"
            )
            bind = {"ward_code": params["ward_code"], "period": params["period"]}
        else:
            sql = (
                "SELECT * FROM v_his_operation "
                "WHERE started_at >= :from_ts AND started_at < :to_ts"
            )
            bind = {"from_ts": params["from"], "to_ts": params["to"]}
        cursor.execute(sql, bind)
        description = cursor.description or []
        column_names = [col[0] for col in description]
        return column_names, [tuple(row) for row in cursor.fetchall()]

    # -- 行映射（逐字段 + 类型与空值校验，非法值进错误清单，不静默填默认） -------

    @staticmethod
    def _schema_errors(rows: list[dict], required: tuple[str, ...], day_aliases=()) -> list[str]:
        """列级校验：行键缺必填列（视图被改名）→ 返回缺失列名清单。"""
        if not rows:
            return []
        keys = set(rows[0].keys())
        missing = [name for name in required if name not in keys]
        if day_aliases:
            if not any(alias in keys for alias in day_aliases):
                missing.append("/".join(day_aliases))
        return missing

    def _map_roster(self, rows: list[dict], source: str) -> tuple[list[DutySlot], list[RowError]]:
        missing = self._schema_errors(rows, ROSTER_REQUIRED_COLUMNS, ROSTER_DAY_ALIASES)
        if missing:
            raise _DbFailure(
                "E_DB_FIELD_MISSING",
                f"排班视图返回字段与期望不符（被厂商改名？），缺列：{', '.join(missing)}",
            )
        slots: list[DutySlot] = []
        errors: list[RowError] = []
        for index, row in enumerate(rows, start=1):
            day_key = next((alias for alias in ROSTER_DAY_ALIASES if alias in row), None)
            raw_day = row.get(day_key) if day_key else None
            staff_id = str(row.get("staff_id") or "").strip()
            ward_code = str(row.get("ward_code") or "").strip()
            staff_level = str(row.get("staff_level") or "").strip()
            if not staff_id:
                errors.append(RowError(source, index, "E_PARSE_EMPTY_FIELD", "工号为空", raw=str(row)[:200]))
                continue
            if not ward_code:
                errors.append(RowError(source, index, "E_PARSE_EMPTY_FIELD", "病区编码为空", raw=str(row)[:200]))
                continue
            if not staff_level:
                # 缺级别**不填默认**：进错误清单交人工 / 能力探测降级
                errors.append(
                    RowError(source, index, "E_PARSE_EMPTY_FIELD", "级别（staff_level）为空，不做默认值兜底", raw=str(row)[:200])
                )
                continue
            try:
                day = self._to_date(raw_day)
            except ValueError as exc:
                errors.append(RowError(source, index, "E_PARSE_BAD_TIME", f"日期无法解析：{exc}", raw=str(row)[:200]))
                continue
            try:
                is_workday = self._to_bool(row.get("is_workday"), "is_workday")
            except ValueError as exc:
                errors.append(RowError(source, index, "E_PARSE_BAD_BOOL", str(exc), raw=str(row)[:200]))
                continue
            slots.append(
                DutySlot(
                    ward_code=ward_code,
                    day=day,
                    staff_id=staff_id,
                    staff_name=str(row.get("staff_name") or "").strip(),
                    staff_level=staff_level,
                    is_workday=is_workday,
                    shift=str(row.get("shift") or "").strip(),
                    source_file=source,
                    source_line=index,
                )
            )
        return slots, errors

    def _map_operations(self, rows: list[dict], source: str) -> tuple[list[OperationEvent], list[RowError]]:
        missing = self._schema_errors(rows, OPERATION_REQUIRED_COLUMNS)
        if missing:
            raise _DbFailure(
                "E_DB_FIELD_MISSING",
                f"手术视图返回字段与期望不符（被厂商改名？），缺列：{', '.join(missing)}",
            )
        operations: list[OperationEvent] = []
        errors: list[RowError] = []
        for index, row in enumerate(rows, start=1):
            operation_no = str(row.get("operation_no") or "").strip()
            staff_id = str(row.get("staff_id") or "").strip()
            if not operation_no:
                errors.append(RowError(source, index, "E_PARSE_EMPTY_FIELD", "手术编号为空", raw=str(row)[:200]))
                continue
            if not staff_id:
                errors.append(RowError(source, index, "E_PARSE_EMPTY_FIELD", "术者工号为空", raw=str(row)[:200]))
                continue
            try:
                started_at, _ = parse_time(str(row["started_at"]))
                ended_at, _ = parse_time(str(row["ended_at"]))
            except (ValueError, KeyError) as exc:
                errors.append(RowError(source, index, "E_PARSE_BAD_TIME", f"手术起止时间无法解析：{exc}", raw=str(row)[:200]))
                continue
            try:
                is_emergency = self._to_bool(row.get("is_emergency"), "is_emergency")
            except ValueError as exc:
                errors.append(RowError(source, index, "E_PARSE_BAD_BOOL", str(exc), raw=str(row)[:200]))
                continue
            minute_precision = (
                started_at.minute != 0 or started_at.second != 0
                or ended_at.minute != 0 or ended_at.second != 0
            )
            operations.append(
                OperationEvent(
                    operation_no=operation_no,
                    staff_id=staff_id,
                    started_at=started_at,
                    ended_at=ended_at,
                    is_emergency=is_emergency,
                    minute_precision=minute_precision,
                    source_file=source,
                    source_line=index,
                )
            )
        return operations, errors

    @staticmethod
    def _to_date(value: Any) -> dt.date:
        if isinstance(value, dt.datetime):
            return value.date()
        if isinstance(value, dt.date):
            return value
        text = str(value or "").strip()
        if not text:
            raise ValueError("日期为空")
        return dt.date.fromisoformat(text[:10])

    @staticmethod
    def _to_bool(value: Any, field_name: str) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            if value == 1:
                return True
            if value == 0:
                return False
            raise ValueError(f"{field_name} 取值 {value!r} 不是布尔（是 / 否）")
        text = str(value or "").strip()
        if text in {"是", "Y", "y", "true", "True", "1"}:
            return True
        if text in {"否", "N", "n", "false", "False", "0"}:
            return False
        raise ValueError(f"{field_name} 取值「{text}」不是「是 / 否」")

    def _stale_or_empty(
        self, kind: str, ward_code: str, period: str, source: str, errors: list[RowError]
    ) -> FetchResult:
        cached = self._cache.load(kind, ward_code, period)
        if cached:
            return FetchResult(
                kind=kind, data=cached, errors=errors, source_file=source, carried_over=True
            )
        return FetchResult(kind=kind, data=[], errors=errors, source_file=source)