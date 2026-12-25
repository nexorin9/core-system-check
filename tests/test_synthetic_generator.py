"""任务 18 测试：规模化合成病区执行数据生成器。

覆盖（task.json #18 proof 逐项对应）：

* 同一随机种子两次生成产物**逐字节一致**（sha256 比对，含 xlsx——zip 条目与
  文档属性时间戳已冻结）；
* 规模断言：tests/scale/ 已提交产物 ≥2000 条记录且覆盖 ≥2 病区 × ≥6 期间；
* 十类脏形态开关**逐项可触发**：解析级形态用 ``adapters.file_drop.read_records``
  只读调用断言 RowError 或字段特征；``duplicate_record_id`` 与 ``merged_cells``
  的检出归属适配层 / 判定内核任务（本测试只断言形态确实落盘，留注释说明）；
* 生成器**不访问网络**：socket 封禁 + 传输层注入失败也不影响生成（离线快照日历）。
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import importlib.util
import pathlib
import re
import socket

import pytest

from core_system_check.adapters.file_drop import read_duty_slots, read_records
from core_system_check.calendars import CalendarFetchError
from core_system_check.calendars import fetch as cal_fetch

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "gen_synthetic.py"
SCALE = ROOT / "tests" / "scale"

ARTIFACT_NAMES = (
    "round_export.csv",
    "round_export.xlsx",
    "duty_roster.csv",
    "operations.csv",
    "manifest.json",
    "README.md",
)

# 脏形态测试用小规模（快且各注入点仍有非零样本）；已提交产物用默认规模。
SMALL = ["--wards", "2", "--periods", "2", "--records-per-period", "80"]


@pytest.fixture(scope="module")
def gen():
    spec = importlib.util.spec_from_file_location("gen_synthetic_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(mod, out_dir: pathlib.Path, extra=()) -> pathlib.Path:
    rc = mod.main(["--out", str(out_dir), "--no-log", *SMALL, *extra])
    assert rc == 0
    return out_dir


def _sha(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# 可复现性与规模（已提交产物）
# ---------------------------------------------------------------------------


def test_same_seed_byte_identical(gen, tmp_path):
    """同一随机种子两次生成：六个产物逐字节一致（sha256 比对）。"""
    a = _run(gen, tmp_path / "a", ["--seed", "7"])
    b = _run(gen, tmp_path / "b", ["--seed", "7"])
    for name in ARTIFACT_NAMES:
        assert _sha(a / name) == _sha(b / name), f"{name} 同种子产物不一致"
    # 不同种子必须不同（随机性确实生效，不是写死数据）
    c = _run(gen, tmp_path / "c", ["--seed", "8"])
    assert _sha(a / "round_export.csv") != _sha(c / "round_export.csv")


def test_committed_scale_records_wards_periods():
    """tests/scale/ 已提交产物：≥2000 条记录、≥2 病区、≥6 期间，全部可解析。"""
    result = read_records(SCALE / "round_export.csv")
    assert len(result.records) >= 2000
    assert result.failed_lines == 0  # 默认干净数据：无脏行
    wards = {r.ward_code for r in result.records}
    periods = {r.occurred_at.strftime("%Y-%m") for r in result.records}
    assert len(wards) >= 2
    assert len(periods) >= 6
    assert all(r.ward_code for r in result.records)


def test_committed_roster_and_operations():
    """排班表可被 read_duty_slots 全量解析；手术表列结构齐备。"""
    slots, errors, encoding = read_duty_slots(SCALE / "duty_roster.csv")
    assert encoding == "utf-8"
    assert errors == []
    assert len(slots) >= 1000
    assert {s.ward_code for s in slots} >= {"WARD01", "WARD02"}
    with (SCALE / "operations.csv").open(encoding="utf-8", newline="") as handle:
        ops = list(csv.DictReader(handle))
    assert len(ops) >= 50
    assert set(ops[0]) == {"operation_no", "staff_id", "started_at", "ended_at", "is_emergency"}
    assert {op["is_emergency"] for op in ops} <= {"是", "否"}


def test_committed_calendar_consistency_and_holiday_gap():
    """时间分布按快照日历：法定假日排班 is_workday=否 且查房稀疏；调休上班日反之。"""
    result = read_records(SCALE / "round_export.csv")
    slots, _, _ = read_duty_slots(SCALE / "duty_roster.csv")
    holiday = dt.date(2026, 2, 16)     # 春节假期内（周一）
    workday = dt.date(2026, 2, 25)     # 普通工作日（周三）
    adjusted = dt.date(2026, 2, 14)    # 周六调休上班日
    assert {s.is_workday for s in slots if s.day == holiday} == {False}
    assert {s.is_workday for s in slots if s.day == workday} == {True}
    assert {s.is_workday for s in slots if s.day == adjusted} == {True}
    rounds_on = lambda day: sum(  # noqa: E731
        1 for r in result.records if r.day == day and r.record_type == "查房"
    )
    assert rounds_on(holiday) <= 3  # 假日缺口：查房稀疏
    assert rounds_on(workday) > rounds_on(holiday)
    assert rounds_on(adjusted) >= 1  # 调休上班日照常有执行记录


def test_generation_log_appended(gen, tmp_path):
    """生成耗时与产物 sha256 摘要追加写入产品目录 logs/gen_synthetic.log。"""
    log_path = ROOT / "logs" / "gen_synthetic.log"
    before = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    rc = gen.main(["--out", str(tmp_path / "logged"), "--seed", "99"])
    assert rc == 0
    after = log_path.read_text(encoding="utf-8")
    assert after.startswith(before)  # 只追加不改写
    assert len(after) > len(before)
    last = after.splitlines()[-1]
    assert "seed=99" in last
    assert "sha256" in last
    assert "duration=" in last


# ---------------------------------------------------------------------------
# 十类脏形态：逐项开关、逐项断言
# ---------------------------------------------------------------------------


def test_dirty_multi_header(gen, tmp_path):
    """multi-header：抬头 / 导出条件行落在列名行之前；读取器仍能在前 12 行内定位表头。"""
    out = _run(gen, tmp_path, ["--dirty", "multi-header"])
    text = (out / "round_export.csv").read_bytes().decode("gb18030")
    lines = text.splitlines()
    assert "病区编码" not in lines[0]  # 第一行不是列名行
    assert "导出表" in lines[0] and "导出条件" in lines[1]
    header_at = next(i for i, line in enumerate(lines[:12]) if line.startswith("病区编码,"))
    assert header_at >= 2
    result = read_records(out / "round_export.csv")
    assert len(result.records) > 0 and result.failed_lines == 0


def test_dirty_merged_cells(gen, tmp_path):
    """merged-cells：续行病区编码留空确实落盘；适配层 FILL_DOWN 回填后记录病区不空。

    检出说明：该形态由 ``file_drop.read_records`` 的合并单元格回填（FILL_DOWN_COLUMNS）
    承接，属既有适配层能力（本任务不改 file_drop.py）；此处断言「文件内形态存在 +
    回填后字段特征正确」。
    """
    out = _run(gen, tmp_path, ["--dirty", "merged-cells"])
    rows = list(csv.reader((out / "round_export.csv").read_bytes().decode("gb18030").splitlines()))
    data_rows = rows[1:]  # 干净默认无多表头：第 0 行是列名
    blanked = [r for r in data_rows if len(r) > 0 and r[0] == ""]
    assert len(blanked) >= 1  # 首列空值残留确实落盘
    result = read_records(out / "round_export.csv")
    assert all(r.ward_code for r in result.records)  # 回填后无空病区
    assert result.failed_lines == 0


def test_dirty_gb18030_rare(gen, tmp_path):
    """gb18030-rare：扩展区生僻字以 GB18030 落盘并可被读取器解码。"""
    out = _run(gen, tmp_path, ["--dirty", "gb18030-rare"])
    raw = (out / "round_export.csv").read_bytes()
    text = raw.decode("gb18030")  # 必须是合法 GB18030
    assert "䶮" in text or "𠀀" in text
    result = read_records(out / "round_export.csv")
    assert result.encoding in {"gb18030", "gbk", "gb2312"}
    hit = [r for r in result.records if "䶮" in r.staff_name or "𠀀" in r.staff_name
           or "䶮" in r.text or "𠀀" in r.text]
    assert len(hit) >= 1


def test_dirty_empty_values(gen, tmp_path):
    """empty-values：必填字段空值被检出为 RowError；可选字段空值落盘为字段特征。"""
    out = _run(gen, tmp_path, ["--dirty", "empty-values"])
    result = read_records(out / "round_export.csv")
    codes = {e.code for e in result.errors}
    assert "E_PARSE_EMPTY_FIELD" in codes  # 记录编号为空
    assert "E_PARSE_BAD_TIME" in codes     # 发生时间为空
    assert any(r.staff_name == "" for r in result.records)  # 可选空值不报错但可观察


def test_dirty_missing_columns(gen, tmp_path):
    """missing-columns：字段数少于表头的脏行检出 E_PARSE_MISSING_COLUMN。"""
    out = _run(gen, tmp_path, ["--dirty", "missing-columns"])
    result = read_records(out / "round_export.csv")
    assert any(e.code == "E_PARSE_MISSING_COLUMN" for e in result.errors)


def test_dirty_rows_extra_fields(gen, tmp_path):
    """dirty-rows：字段数多于表头的脏行检出 E_PARSE_EXTRA_COLUMN。"""
    out = _run(gen, tmp_path, ["--dirty", "dirty-rows"])
    result = read_records(out / "round_export.csv")
    assert any(e.code == "E_PARSE_EXTRA_COLUMN" for e in result.errors)


def test_dirty_hour_only_timestamps(gen, tmp_path):
    """hour-only-timestamps：时间串只到小时 → minute_precision=False。"""
    out = _run(gen, tmp_path, ["--dirty", "hour-only-timestamps"])
    result = read_records(out / "round_export.csv")
    assert any(not r.minute_precision for r in result.records)
    text = (out / "round_export.csv").read_bytes().decode("gb18030")
    # 只到小时的时间串形如「2026-01-05 08,」（分钟形态是「08:30,」，不会误配）
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2},", text)


def test_dirty_duplicate_record_id(gen, tmp_path):
    """duplicate-record-id：同 record_id 两条内容冲突记录确实落盘。

    检出说明：``E_DUPLICATE_RECORD_ID`` 已在基础错误表登记，但 ``file_drop.read_records``
    当前不做同键冲突检测（属适配层 / 判定内核任务范围，本任务不改 file_drop.py）；
    此处只断言形态存在：同一记录编号出现 ≥2 行，且发生时间 / 正文不一致。
    """
    out = _run(gen, tmp_path, ["--dirty", "duplicate-record-id"])
    rows = list(csv.reader((out / "round_export.csv").read_bytes().decode("gb18030").splitlines()))
    header, data_rows = rows[0], rows[1:]
    id_index = header.index("记录编号")
    time_index = header.index("发生时间")
    text_index = header.index("记录正文")
    by_id: dict[str, list[list[str]]] = {}
    for row in data_rows:
        if len(row) > id_index and row[id_index]:
            by_id.setdefault(row[id_index], []).append(row)
    conflicts = [
        group for group in by_id.values()
        if len(group) >= 2
        and len({g[time_index] for g in group}) >= 2
        and len({g[text_index] for g in group}) >= 2
    ]
    assert len(conflicts) >= 1


def test_dirty_cross_ward_proxy(gen, tmp_path):
    """cross-ward-proxy：查房人不在同病区排班集合内（且在别的病区排班内）。"""
    out = _run(gen, tmp_path, ["--dirty", "cross-ward-proxy"])
    slots, _, _ = read_duty_slots(out / "duty_roster.csv")
    staff_by_ward: dict[str, set[str]] = {}
    for slot in slots:
        staff_by_ward.setdefault(slot.ward_code, set()).add(slot.staff_id)
    result = read_records(out / "round_export.csv")
    proxies = [
        r for r in result.records
        if r.staff_id and r.staff_id not in staff_by_ward.get(r.ward_code, set())
    ]
    assert len(proxies) >= 1
    # 代管查房人确实存在于其他病区的排班里
    other_ward_staff = set().union(*(s for w, s in staff_by_ward.items() if w != proxies[0].ward_code))
    assert proxies[0].staff_id in other_ward_staff


def test_dirty_all_switches_combine(gen, tmp_path):
    """--dirty-all：十类开关一次全开，产物仍完整落盘且可解析。"""
    out = _run(gen, tmp_path, ["--dirty-all"])
    for name in ARTIFACT_NAMES:
        assert (out / name).exists()
    result = read_records(out / "round_export.csv")
    assert len(result.records) > 0


# ---------------------------------------------------------------------------
# 不访问网络
# ---------------------------------------------------------------------------


def test_generator_does_not_touch_network(gen, tmp_path, monkeypatch):
    """生成器不访问网络：socket 封禁 + 日历传输层注入失败，生成照常完成。"""

    class BlockedSocket:
        def __init__(self, *args, **kwargs):
            raise AssertionError("生成器不得访问网络（socket 被测试封禁）")

    monkeypatch.setattr(socket, "socket", BlockedSocket)

    def _boom(self, url):  # 即使有人误走 live 抓取，也会在这里炸出来
        raise CalendarFetchError("E_CAL_NET_UNREACHABLE", "测试注入：网络不可达")

    monkeypatch.setattr(cal_fetch.HttpTransport, "get", _boom)

    out = tmp_path / "offline"
    assert gen.main(["--out", str(out), "--no-log", *SMALL]) == 0
    assert (out / "round_export.csv").exists()
    result = read_records(out / "round_export.csv")
    assert len(result.records) > 0