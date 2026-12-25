"""任务 23：HIS Oracle 只读视图读 + 三类失败路径。

替身口径：oracledb 驱动本环境装不上，用注入的 connection_factory 替身 +
sys.modules 注入假 oracledb 模块验证——替身只是**测试数据层**；产品代码保留
真实 DB-API 协议边界（callfunc / execute / cursor.description / 绑定变量）。
"""

from __future__ import annotations

import sys
import types

import pytest

from core_system_check.adapters.his_db import HisDbAdapter

DSN = "TEST-DSN-SECRET:1521/HIS"
PWD = "TEST-PWD-SECRET"


# ---------------------------------------------------------------------------
# 替身连接（DB-API 形态）
# ---------------------------------------------------------------------------


class _FakeOutCursor:
    def __init__(self, columns, rows):
        self.column_names = columns
        self._rows = rows

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self.description = None

    def callfunc(self, name, cursor_type, *params):
        assert cursor_type == "FAKE-CURSOR-TYPE", "callfunc 必须带上驱动游标类型"
        self._conn.calls.append((name, params))
        if self._conn.exc is not None:
            raise self._conn.exc
        columns, rows = self._conn.results["roster" if "DUTY_ROSTER" in name else "operations"]
        return _FakeOutCursor(columns, rows)

    def execute(self, sql, bind=None):
        self._conn.sqls.append((sql, bind))
        if self._conn.exc is not None:
            raise self._conn.exc
        key = "roster" if "v_his_duty_roster" in sql else "operations"
        columns, rows = self._conn.results[key]
        self.description = [(col,) for col in columns]
        self._rows = rows

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _FakeConnection:
    def __init__(self, results=None, exc=None):
        self.results = results or {}
        self.exc = exc
        self.calls = []
        self.sqls = []
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def close(self):
        self.closed = True


ROSTER_COLS = ["WARD_CODE", "DUTY_DATE", "STAFF_ID", "STAFF_NAME", "STAFF_TITLE", "STAFF_LEVEL", "IS_WORKDAY", "SHIFT"]
ROSTER_ROWS = [
    ("WARD01", "2026-03-02", "10023", "张伟", "主任医师", "高", "是", "白班"),
    ("WARD01", "2026-03-07", "10023", "张伟", "主任医师", "高", "否", "白班"),
]
OP_COLS = ["OPERATION_NO", "STAFF_ID", "STARTED_AT", "ENDED_AT", "IS_EMERGENCY"]
OP_ROWS = [
    ("OP-20260311-01", "10023", "2026-03-11 09:00", "2026-03-11 11:30", "否"),
    ("OP-20260312-01", "10024", "2026-03-12 08:00", "2026-03-12 09:30", "是"),
]


def _adapter(query_style="callfunc", **kwargs) -> HisDbAdapter:
    kwargs.setdefault("dsn", DSN)
    kwargs.setdefault("password", PWD)
    return HisDbAdapter(query_style=query_style, **kwargs)


# ---------------------------------------------------------------------------
# 成功路径：逐字段映射为内部结构
# ---------------------------------------------------------------------------


def test_success_duty_slots_callfunc_style():
    conn = _FakeConnection(results={"roster": (ROSTER_COLS, ROSTER_ROWS)})
    adapter = _adapter(connection_factory=lambda: conn)
    result = adapter.fetch_duty_slots("WARD01", "2026-03")

    assert result.errors == [] and result.carried_over is False
    assert len(result.data) == 2
    first = result.data[0]
    assert first.ward_code == "WARD01"
    assert (first.day.year, first.day.month, first.day.day) == (2026, 3, 2)
    assert first.staff_id == "10023"
    assert first.staff_name == "张伟"
    assert first.staff_level == "高"
    assert first.is_workday is True
    assert first.shift == "白班"
    assert first.source_line == 1
    assert result.data[1].is_workday is False  # 2026-03-07 非工作日
    # DB-API 边界：callfunc 带包名与绑定参数
    assert conn.calls == [("HIS_PKG_DUTY_ROSTER", ("WARD01", "2026-03"))]


def test_success_operations_field_by_field():
    conn = _FakeConnection(results={"operations": (OP_COLS, OP_ROWS)})
    adapter = _adapter(connection_factory=lambda: conn)
    import datetime as dt

    result = adapter.fetch_operations(dt.datetime(2026, 3, 11), dt.datetime(2026, 3, 13))
    assert result.errors == []
    assert len(result.data) == 2
    op = result.data[0]
    assert op.operation_no == "OP-20260311-01"
    assert op.staff_id == "10023"
    assert (op.started_at.hour, op.started_at.minute) == (9, 0)
    assert (op.ended_at.hour, op.ended_at.minute) == (11, 30)
    assert op.is_emergency is False
    assert op.minute_precision is True
    assert result.data[1].is_emergency is True
    assert conn.calls == [("HIS_PKG_OPERATION", (dt.datetime(2026, 3, 11), dt.datetime(2026, 3, 13)))]


def test_view_style_uses_bind_variables():
    conn = _FakeConnection(results={"roster": (ROSTER_COLS, ROSTER_ROWS[:1])})
    adapter = _adapter(query_style="view", connection_factory=lambda: conn)
    result = adapter.fetch_duty_slots("WARD01", "2026-03")
    assert len(result.data) == 1
    sql, bind = conn.sqls[0]
    assert "v_his_duty_roster" in sql
    assert ":ward_code" in sql and ":period" in sql  # 绑定变量，不拼串
    assert bind == {"ward_code": "WARD01", "period": "2026-03"}


def test_day_alias_duty_date_accepted():
    cols = ["WARD_CODE", "DUTY_DATE", "STAFF_ID", "STAFF_NAME", "STAFF_TITLE", "STAFF_LEVEL", "IS_WORKDAY", "SHIFT"]
    conn = _FakeConnection(results={"roster": (cols, ROSTER_ROWS[:1])})
    adapter = _adapter(query_style="view", connection_factory=lambda: conn)
    result = adapter.fetch_duty_slots("WARD01", "2026-03")
    assert result.data[0].day.isoformat() == "2026-03-02"


# ---------------------------------------------------------------------------
# 三类失败路径：独立错误码
# ---------------------------------------------------------------------------


def test_unreachable_network_or_dsn():
    def factory():
        raise Exception("ORA-12541: TNS:no listener")

    result = _adapter(connection_factory=factory).fetch_duty_slots("WARD01", "2026-03")
    assert [e.code for e in result.errors] == ["E_DB_UNREACHABLE"]
    assert result.data == []


def test_no_permission_on_connect():
    def factory():
        raise Exception("ORA-01031: insufficient privileges")

    result = _adapter(connection_factory=factory).fetch_duty_slots("WARD01", "2026-03")
    assert [e.code for e in result.errors] == ["E_DB_NO_PERMISSION"]


def test_no_permission_on_execute_ora_00942():
    """无 EXECUTE 权限在查询期抛出（ORA-00942）同样归类 E_DB_NO_PERMISSION。"""
    conn = _FakeConnection(exc=Exception("ORA-00942: table or view does not exist"))
    result = _adapter(connection_factory=lambda: conn).fetch_duty_slots("WARD01", "2026-03")
    assert [e.code for e in result.errors] == ["E_DB_NO_PERMISSION"]


def test_renamed_view_missing_staff_level():
    """视图被厂商改名：行键缺 staff_level → E_DB_FIELD_MISSING（不猜）。"""
    cols = ["WARD_CODE", "DUTY_DATE", "STAFF_ID", "STAFF_NAME", "IS_WORKDAY", "SHIFT"]  # 缺 STAFF_LEVEL
    conn = _FakeConnection(results={"roster": (cols, [("WARD01", "2026-03-02", "10023", "张伟", "是", "白班")])})
    result = _adapter(connection_factory=lambda: conn).fetch_duty_slots("WARD01", "2026-03")
    assert [e.code for e in result.errors] == ["E_DB_FIELD_MISSING"]
    assert "staff_level" in result.errors[0].detail
    assert result.data == []


def test_operations_missing_columns():
    cols = ["OPERATION_NO", "STAFF_ID", "STARTED_AT"]  # 缺 ended_at / is_emergency
    conn = _FakeConnection(results={"operations": (cols, [("OP-1", "10023", "2026-03-11 09:00")])})
    import datetime as dt

    result = _adapter(connection_factory=lambda: conn).fetch_operations(dt.datetime(2026, 3, 11), dt.datetime(2026, 3, 12))
    assert [e.code for e in result.errors] == ["E_DB_FIELD_MISSING"]


def test_driver_missing_production_path(monkeypatch):
    """环境无 oracledb 驱动时，生产路径（无注入替身）显式报 E_DB_DRIVER_MISSING。"""
    monkeypatch.setitem(sys.modules, "oracledb", None)  # 让 import oracledb 确定性抛 ImportError
    adapter = HisDbAdapter(dsn=DSN, password=PWD)  # 无 connection_factory
    result = adapter.fetch_duty_slots("WARD01", "2026-03")
    assert [e.code for e in result.errors] == ["E_DB_DRIVER_MISSING"]


def test_production_path_reads_env_credentials(monkeypatch):
    """生产路径：DSN / 口令从环境变量读，以 his_ro_user 建连；错误文本不回显。"""
    monkeypatch.setenv("HIS_DB_DSN", DSN)
    monkeypatch.setenv("HIS_DB_PASSWORD", PWD)
    captured = {}

    def _fake_connect(user, password, dsn):
        captured.update(user=user, dsn=dsn, pwd_len=len(password))
        raise Exception("ORA-12541: TNS:no listener")

    fake_oracledb = types.SimpleNamespace(DB_TYPE_CURSOR="FAKE-CURSOR-TYPE", connect=_fake_connect)
    monkeypatch.setitem(sys.modules, "oracledb", fake_oracledb)

    adapter = HisDbAdapter()  # 全走环境变量
    result = adapter.fetch_duty_slots("WARD01", "2026-03")
    assert captured["user"] == "his_ro_user"
    assert captured["dsn"] == DSN
    assert [e.code for e in result.errors] == ["E_DB_UNREACHABLE"]
    blob = " ".join(e.detail for e in result.errors) + str(result.summary())
    assert PWD not in blob
    assert DSN not in blob


def test_error_text_never_echoes_password_or_dsn():
    """替身路径：连接异常文本携带口令与 DSN 时，错误清单必须脱敏。"""

    def factory():
        raise Exception(f"connect failed user=his_ro_user password={PWD} dsn={DSN} ORA-12541")

    result = _adapter(connection_factory=factory).fetch_duty_slots("WARD01", "2026-03")
    blob = " ".join(e.detail for e in result.errors)
    assert PWD not in blob
    assert DSN not in blob
    assert "***" in blob


# ---------------------------------------------------------------------------
# 非法值进错误清单（不静默填默认）+ 部分失败隔离 + 沿用上次结果
# ---------------------------------------------------------------------------


def test_bad_values_go_to_error_list_without_defaults():
    cols = ROSTER_COLS
    rows = [
        ("WARD01", "2026-03-02", "10023", "张伟", "主任医师", "高", "是", "白班"),
        ("WARD01", "2026-03-03", "10024", "李静", "主治医师", "", "是", "白班"),  # 级别为空
        ("WARD01", "2026-03-03", "", "王强", "住院医师", "低", "是", "白班"),  # 工号为空
        ("WARD01", "2026-03-04", "10025", "王强", "住院医师", "低", "大概", "白班"),  # 布尔非法
    ]
    conn = _FakeConnection(results={"roster": (cols, rows)})
    result = _adapter(connection_factory=lambda: conn).fetch_duty_slots("WARD01", "2026-03")
    assert len(result.data) == 1  # 只有第一行合法
    assert result.partial_failure is True
    codes = [(e.line_no, e.code) for e in result.errors]
    assert codes == [
        (2, "E_PARSE_EMPTY_FIELD"),  # staff_level 为空
        (3, "E_PARSE_EMPTY_FIELD"),  # staff_id 为空
        (4, "E_PARSE_BAD_BOOL"),  # is_workday 非法
    ]
    # 没有任何代码路径给缺失字段补默认值
    assert result.data[0].staff_level == "高"


def test_failure_keeps_previous_result():
    state = {"results": {"roster": (ROSTER_COLS, ROSTER_ROWS)}}
    conn_holder = {}

    def factory():
        if state["results"] is None:
            raise Exception("ORA-12541: TNS:no listener")
        return _FakeConnection(results=state["results"])

    adapter = _adapter(connection_factory=factory)
    first = adapter.fetch_duty_slots("WARD01", "2026-03")
    assert len(first.data) == 2

    state["results"] = None
    second = adapter.fetch_duty_slots("WARD01", "2026-03")
    assert second.carried_over is True
    assert len(second.data) == 2
    assert [e.code for e in second.errors] == ["E_DB_UNREACHABLE"]
    assert second.summary()["carried_over_text"] == "沿用上次结果"


def test_fetch_records_unsupported_on_his():
    result = _adapter(connection_factory=lambda: _FakeConnection()).fetch_records("WARD01", "2026-03")
    assert result.data == []
    assert [e.code for e in result.errors] == ["E_SOURCE_UNSUPPORTED"]