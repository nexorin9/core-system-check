"""规模化合成病区执行数据生成器（任务 18 · M-J 数据基座 2/2）。

真实院内数据本轮不可得，性能与规模验收需要「体量够、形态脏、可重跑」的底座。
本脚本只产出**像真实导出的文件**，不产出任何判定结论——判定 truth 以人工标注的
金标准夹具（tests 下 ``gold/`` 目录）为准，合成产物只进 ``tests/scale/``，
两者物理分开（防自证循环底线；本脚本也绝不向金标准目录写任何数据）。

纪律：

* **固定随机种子可复现**：所有随机性来自单个 ``random.Random(seed)``；排序稳定；
  产物内不含生成时刻时间戳（xlsx 的 zip 条目与文档属性时间戳一律冻结）。
  同种子两次生成产物逐字节一致（sha256 比对）。生成耗时只追加写
  ``logs/gen_synthetic.log``。
* **不访问网络**：工作日历只用任务 17 的离线快照（``build_calendar(..., offline=True)``）。
* **脱敏占位**：住院号用「脱敏样例-XXXX」式占位；记录编号 / 手术编号用 SYN 前缀；
  不伪造像真实的批次号 / 住院号组合。
* **十类脏形态独立开关**（``--dirty``，默认全关 = 干净数据），见 :data:`DIRTY_FORMS`。

用法（产品目录根下）::

    python scripts/gen_synthetic.py                          # 默认参数 → tests/scale/
    python scripts/gen_synthetic.py --dirty-all --seed 7 --out /tmp/x
    python scripts/gen_synthetic.py --dirty multi-header --dirty hour-only-timestamps
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import pathlib
import random
import re
import sys
import time
import zipfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from core_system_check.calendars import build_calendar  # noqa: E402  （任务 17 快照日历）

# ---------------------------------------------------------------------------
# 常量：列结构对齐 tests/samples/ 的真实形态
# ---------------------------------------------------------------------------

#: 十类脏形态开关名（默认全关）。
DIRTY_FORMS = (
    "multi-header",            # 多表头（抬头 + 导出条件行）
    "merged-cells",            # 合并单元格残留：续行病区编码 / 记录类型空值
    "gb18030-rare",            # GB18030 生僻字（扩展区汉字，姓名 + 正文）
    "empty-values",            # 必填字段空值（记录编号 / 发生时间）与可选字段空值（姓名）
    "long-fields",             # 超长字段（>500 字）
    "missing-columns",         # 缺列脏行（字段数少于表头）
    "dirty-rows",              # 字段数不符脏行（字段数多于表头）
    "hour-only-timestamps",    # 时间戳只到小时
    "duplicate-record-id",     # 同 record_id 两条内容冲突记录
    "cross-ward-proxy",        # 跨科室代管查房：查房人不在该病区排班内
)

RECORD_HEADER = [
    "病区编码", "记录编号", "住院号", "记录类型", "发生时间",
    "医师工号", "医师姓名", "医师职称", "记录正文",
]
ROSTER_HEADER = ["病区编码", "日期", "工号", "姓名", "职称", "级别", "是否工作日", "班次"]
OPERATIONS_HEADER = ["operation_no", "staff_id", "started_at", "ended_at", "is_emergency"]

TITLE_ROWS_TEMPLATE = [
    "XX市第一人民医院 病区执行记录导出表（规模合成数据）",
    "导出条件：全部病区、期间 {start}～{end}（合成数据，仅测试使用）",
]

#: GB18030 扩展区生僻字（与 tests/samples 同款口径：䶮 U+4DAE、𠀀 U+20000，均可 gb18030 编码）
RARE_NAMES = ["王䶮", "李𠀀", "张䶮", "刘𠀀", "陈䶮"]
RARE_TEXT_SUFFIX = " 含GB18030扩展区生僻字䶮𠀀的测试记录。"

#: 固定冻结时间戳：xlsx 的文档属性与 zip 条目时间一律用它，保证逐字节可复现。
FROZEN_TS = dt.datetime(2026, 1, 1, 0, 0, 0)
FROZEN_ZIP_DATE = (2026, 1, 1, 0, 0, 0)

SURNAME_POOL = "王李张刘陈杨黄赵吴周徐孙马朱胡郭何林"
GIVEN_POOL = [
    "建国", "志强", "秀英", "海燕", "美玲", "晓东", "文博", "雅静", "子轩", "雨泽",
    "思远", "俊杰", "咏梅", "春兰", "秋霞", "国强", "玉梅", "春华", "立新", "丹",
]

TITLES = [
    ("主任医师", "高"),
    ("副主任医师", "高"),
    ("主治医师", "中"),
    ("主治医师", "中"),
    ("住院医师", "低"),
]

ROUND_TEXTS = [
    "查房记录：患者一般情况可，夜间睡眠尚可，嘱继续观察血压变化。",
    "查房记录：晨间查房，评估心功能，复查心电图提示窦性心律。",
    "查房记录：查看患者切口并记录敷料情况，交代抗感染用药。",
    "查房记录：评估患者术后腹痛情况并记录肠鸣音，汇报上级医师。",
    "查房记录：查看患者术后进食与排气情况并记录体温，交代注意事项。",
    "查房记录：记录患者呼吸频率并汇报发热情况，向主诊医师报告。",
    "查房记录：复核电解质结果并记录心率，交代补液量。",
    "查房记录：查看患者下肢水肿并记录尿量，向主治医师汇报。",
    "查房记录：评估患者营养状况并记录体重变化，调整饮食医嘱。",
    "查房记录：查看患者情绪与睡眠情况，向家属交代病情观察要点。",
]
OTHER_TEXTS = {
    "会诊": [
        "会诊记录：应兄弟科室请求会诊，查看患者并给出会诊意见，专科用药调整建议已记录。",
        "会诊记录：麻醉科会诊评估手术耐受，会诊意见已回传申请科室。",
        "会诊记录： ICU 会诊评估转科指征，患者生命体征平稳，会诊意见已记录。",
    ],
    "术前讨论": [
        "术前讨论记录：讨论手术指征与麻醉方案，形成术前结论并记录参加人员。",
        "术前讨论记录：上级医师主持，评估术中风险与应急预案，讨论结论已入病历。",
    ],
    "抢救": [
        "抢救记录：患者夜间突发意识模糊，立即组织抢救，全过程已记录并上报。",
        "抢救记录：患者突发室颤，予除颤与心肺复苏，抢救过程记录完整。",
    ],
    "危急值": [
        "危急值处置：接检验科危急值回报，复查确认并按流程处置，处置三要素已记录。",
        "危急值处置：影像科危急值回报，主诊医师查看并安排复查，处置记录完整。",
    ],
}
#: 其他类型记录的权重（会诊 / 术前讨论 / 抢救 / 危急值）
OTHER_WEIGHTS = [35, 25, 15, 25]
OTHER_TYPES = ["会诊", "术前讨论", "抢救", "危急值"]


# ---------------------------------------------------------------------------
# 期间与日历
# ---------------------------------------------------------------------------


def parse_start_period(text: str) -> dt.date:
    year, month = text.split("-")
    return dt.date(int(year), int(month), 1)


def period_list(start: dt.date, count: int) -> list[tuple[str, dt.date, dt.date]]:
    """返回 [(期间标签 YYYY-MM, 首日, 末日), ...]，月份连续、跨年正确。"""
    out = []
    year, month = start.year, start.month
    for _ in range(count):
        first = dt.date(year, month, 1)
        if month == 12:
            last = dt.date(year, 12, 31)
            year, month = year + 1, 1
        else:
            last = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
            month += 1
        out.append((first.strftime("%Y-%m"), first, last))
    return out


def period_days(first: dt.date, last: dt.date) -> list[dt.date]:
    days = []
    cursor = first
    while cursor <= last:
        days.append(cursor)
        cursor += dt.timedelta(days=1)
    return days


# ---------------------------------------------------------------------------
# 人员池（病区间不相交，供 cross-ward-proxy 注入与排班核对）
# ---------------------------------------------------------------------------


def build_staff(rng: random.Random, ward_count: int) -> dict[str, list[dict]]:
    staff_by_ward: dict[str, list[dict]] = {}
    for w in range(1, ward_count + 1):
        ward_code = f"WARD{w:02d}"
        pool = []
        for i, (title, level) in enumerate(TITLES):
            name = SURNAME_POOL[(w * 7 + i * 3 + rng.randrange(len(SURNAME_POOL))) % len(SURNAME_POOL)] \
                + GIVEN_POOL[(w * 5 + i * 7 + rng.randrange(len(GIVEN_POOL))) % len(GIVEN_POOL)]
            pool.append({
                "staff_id": f"9{w:02d}{i + 1:02d}",
                "staff_name": name,
                "staff_title": title,
                "staff_level": level,
            })
        staff_by_ward[ward_code] = pool
    return staff_by_ward


# ---------------------------------------------------------------------------
# 执行记录生成（干净数据）
# ---------------------------------------------------------------------------


def _fmt(ts: dt.datetime, with_seconds: bool, rng: random.Random) -> str:
    if with_seconds:
        return ts.strftime("%Y-%m-%d %H:%M:%S")
    return ts.strftime("%Y-%m-%d %H:%M")


def round_count_for_day(day: dt.date, calendar, rng: random.Random) -> int:
    """按真实工作日 / 非工作日分布查房次数；法定假日当天记录稀疏。"""
    workday = calendar.is_workday(day)
    if workday is None:
        # 口径未登记年度：退回「周一到周五」推断，并在 README 说明（默认期间不会触发）
        workday = day.weekday() < 5
    if workday:
        return rng.choices([1, 2, 3], weights=[15, 70, 15])[0]
    if calendar.is_holiday(day) is True:
        return rng.choices([0, 1], weights=[85, 15])[0]  # 法定假日缺口：稀疏
    return rng.choices([0, 1], weights=[55, 45])[0]      # 普通周末


def generate_records(
    rng: random.Random,
    wards: list[str],
    periods: list[tuple[str, dt.date, dt.date]],
    records_per_period: int,
    calendar,
    staff_by_ward: dict[str, list[dict]],
) -> list[list[str]]:
    rows: list[list[str]] = []
    for ward_code in wards:
        pool = staff_by_ward[ward_code]
        w_no = int(ward_code[-2:])
        inpatient_pool = [f"脱敏样例-{w_no:02d}{i:02d}" for i in range(1, 31)]
        for _period_label, first, last in periods:
            days = period_days(first, last)
            # 1) 查房：按日计划
            daily_plan: list[tuple[dt.date, int]] = [
                (day, round_count_for_day(day, calendar, rng)) for day in days
            ]
            rounds = [(day, n) for day, n in daily_plan if n > 0]
            rounds_total = sum(n for _, n in rounds)
            if rounds_total > records_per_period:
                # 目标量小于自然查房量：截断（保留前面的日，确定性）
                kept: list[tuple[dt.date, int]] = []
                acc = 0
                for day, n in rounds:
                    if acc + n > records_per_period:
                        kept.append((day, records_per_period - acc))
                        acc = records_per_period
                        break
                    kept.append((day, n))
                    acc += n
                rounds = kept
                rounds_total = acc
            slot_by_day: dict[dt.date, int] = {}
            for day, n in rounds:
                for _ in range(n):
                    with_seconds = rng.random() < 0.1
                    calendar_is_workday = calendar.is_workday(day)
                    if calendar_is_workday is None:
                        calendar_is_workday = day.weekday() < 5
                    if calendar_is_workday:
                        slot = slot_by_day.get(day, 0)
                        slot_by_day[day] = slot + 1
                        if slot == 0:
                            hour = rng.randrange(7, 11)
                        elif slot == 1:
                            hour = rng.randrange(14, 18)
                        else:
                            hour = rng.randrange(19, 20)
                        minute = rng.randrange(0, 60)
                        ts = dt.datetime(
                            day.year, day.month, day.day, hour, minute,
                            rng.randrange(0, 60) if with_seconds else 0,
                        )
                    else:
                        ts = dt.datetime(
                            day.year, day.month, day.day,
                            rng.randrange(9, 16), rng.randrange(0, 60),
                            rng.randrange(0, 60) if with_seconds else 0,
                        )
                    staff = rng.choice(pool)
                    rows.append([
                        ward_code,
                        "",  # 记录编号在排序后统一分配
                        rng.choice(inpatient_pool),
                        "查房",
                        _fmt(ts, with_seconds, rng),
                        staff["staff_id"],
                        staff["staff_name"],
                        staff["staff_title"],
                        rng.choice(ROUND_TEXTS),
                    ])
            # 2) 其他类型（会诊 / 术前讨论 / 抢救 / 危急值）：补足到目标量
            others_total = records_per_period - rounds_total
            workdays = [d for d in days if calendar.is_workday(d) is True]
            nonworkdays = [d for d in days if calendar.is_workday(d) is False]
            if not workdays:
                workdays = days
            if not nonworkdays:
                nonworkdays = [workdays[0]]
            for _ in range(others_total):
                day = rng.choice(workdays) if rng.random() < 0.75 else rng.choice(nonworkdays)
                record_type = rng.choices(OTHER_TYPES, weights=OTHER_WEIGHTS)[0]
                with_seconds = rng.random() < 0.1
                ts = dt.datetime(
                    day.year, day.month, day.day,
                    rng.randrange(8, 20), rng.randrange(0, 60),
                    rng.randrange(0, 60) if with_seconds else 0,
                )
                staff = rng.choice(pool)
                rows.append([
                    ward_code,
                    "",
                    rng.choice(inpatient_pool),
                    record_type,
                    _fmt(ts, with_seconds, rng),
                    staff["staff_id"],
                    staff["staff_name"],
                    staff["staff_title"],
                    rng.choice(OTHER_TEXTS[record_type]),
                ])
    # 稳定排序：病区 → 时间 → 生成序（Python sort 稳定），再分配确定性记录编号
    rows.sort(key=lambda r: (r[0], r[4]))
    for seq, row in enumerate(rows, start=1):
        row[1] = f"SYN{seq:06d}"
    return rows


# ---------------------------------------------------------------------------
# 排班表与手术表
# ---------------------------------------------------------------------------


def generate_roster(
    wards: list[str],
    periods: list[tuple[str, dt.date, dt.date]],
    calendar,
    staff_by_ward: dict[str, list[dict]],
) -> list[list[str]]:
    rows: list[list[str]] = []
    for ward_code in wards:
        pool = staff_by_ward[ward_code]
        for _label, first, last in periods:
            for offset, day in enumerate(period_days(first, last)):
                workday = calendar.is_workday(day)
                if workday is None:
                    workday = day.weekday() < 5  # 口径未登记年度的退路（默认不触发）
                if workday:
                    picks = [pool[(offset + k) % len(pool)] for k in range(3)]
                    shift = "白班"
                else:
                    picks = [pool[offset % len(pool)]]
                    shift = "值班"
                for staff in picks:
                    rows.append([
                        ward_code,
                        day.isoformat(),
                        staff["staff_id"],
                        staff["staff_name"],
                        staff["staff_title"],
                        staff["staff_level"],
                        "是" if workday else "否",
                        shift,
                    ])
    return rows


def generate_operations(
    rng: random.Random,
    wards: list[str],
    periods: list[tuple[str, dt.date, dt.date]],
    calendar,
    staff_by_ward: dict[str, list[dict]],
) -> list[list[str]]:
    rows: list[list[str]] = []
    seq = 0
    for ward_code in wards:
        pool = staff_by_ward[ward_code]
        for _label, first, last in periods:
            days = period_days(first, last)
            workdays = [d for d in days if calendar.is_workday(d) is True] or days
            nonworkdays = [d for d in days if calendar.is_workday(d) is False] or [days[0]]
            for _ in range(rng.randint(6, 12)):
                emergency = rng.random() < 0.2
                day = rng.choice(days) if emergency else (
                    rng.choice(workdays) if rng.random() < 0.8 else rng.choice(nonworkdays)
                )
                if emergency:
                    hour = rng.randrange(0, 24)
                else:
                    hour = rng.randrange(8, 12)
                started = dt.datetime(day.year, day.month, day.day, hour, rng.randrange(0, 60))
                ended = started + dt.timedelta(minutes=rng.randint(60, 240))
                staff = rng.choice(pool)
                seq += 1
                rows.append([
                    f"SYN-OP-{seq:06d}",
                    staff["staff_id"],
                    started.strftime("%Y-%m-%d %H:%M"),
                    ended.strftime("%Y-%m-%d %H:%M"),
                    "是" if emergency else "否",
                ])
    rows.sort(key=lambda r: (r[2], r[0]))
    return rows


# ---------------------------------------------------------------------------
# 十类脏形态注入（每类独立开关；默认全关 = 干净数据）
# ---------------------------------------------------------------------------


def _sample(rng: random.Random, count: int, population: int) -> list[int]:
    count = min(count, population)
    return sorted(rng.sample(range(population), count)) if count > 0 else []


def inject_dirt(
    rng: random.Random,
    rows: list[list[str]],
    dirty: set[str],
    wards: list[str],
    staff_by_ward: dict[str, list[dict]],
) -> list[list[str]]:
    """按固定顺序注入脏形态（顺序固定 → 同种子随机流消费一致 → 可复现）。"""
    n = len(rows)

    # 1) cross-ward-proxy：查房人换成其他病区排班内的医师（病区编码不变）
    if "cross-ward-proxy" in dirty:
        for i in _sample(rng, max(4, n // 400), n):
            ward_code = rows[i][0]
            other = wards[(wards.index(ward_code) + 1) % len(wards)] if len(wards) > 1 else ward_code
            foreign = staff_by_ward[other][0]
            rows[i][5] = foreign["staff_id"]
            rows[i][6] = foreign["staff_name"]
            rows[i][7] = foreign["staff_title"]

    # 2) duplicate-record-id：同 record_id 再插一条时间 / 正文冲突的记录
    if "duplicate-record-id" in dirty:
        dup_at = set(_sample(rng, max(3, n // 500), n))
        if dup_at:
            expanded: list[list[str]] = []
            for i, row in enumerate(rows):
                expanded.append(row)
                if i in dup_at:
                    copy = list(row)
                    base = dt.datetime.strptime(row[4][:16], "%Y-%m-%d %H:%M")
                    copy[4] = (base + dt.timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
                    copy[8] = row[8] + "接口回传版本，正文与文件侧不一致，需质控员核对。"
                    expanded.append(copy)
            rows = expanded

    # 3) merged-cells：合并单元格残留（续行病区编码留空；记录类型仅在与上行相同时留空）
    if "merged-cells" in dirty:
        candidates = [i for i in range(1, n) if rows[i][0] and rows[i][0] == rows[i - 1][0]]
        for j, i in enumerate(_sample(rng, max(1, n // 12), len(candidates)) if candidates else []):
            rows[i][0] = ""
            if j % 2 == 0 and rows[i][3] and rows[i][3] == rows[i - 1][3]:
                rows[i][3] = ""

    # 4) empty-values：必填空值（记录编号 / 发生时间）+ 可选空值（医师姓名）
    if "empty-values" in dirty:
        used: set[int] = set()
        for i in _sample(rng, max(2, n // 600), n):
            if i not in used:
                rows[i][1] = ""
                used.add(i)
        for i in _sample(rng, max(2, n // 700), n):
            if i not in used:
                rows[i][4] = ""
                used.add(i)
        for i in _sample(rng, max(2, n // 600), n):
            if i not in used:
                rows[i][6] = ""
                used.add(i)

    # 5) hour-only-timestamps：时间戳只到小时（分钟精度不足，适配器 minute_precision=False）
    if "hour-only-timestamps" in dirty:
        for i in _sample(rng, max(1, n // 12), n):
            ts = rows[i][4]
            if len(ts) >= 16 and ts[10] == " " and re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}", ts):
                rows[i][4] = ts[:13]

    # 6) long-fields：超长正文（>500 字）
    if "long-fields" in dirty:
        for i in _sample(rng, max(2, n // 800), n):
            rows[i][8] = rows[i][8] + "随访补充记录：" * 120

    # 7) gb18030-rare：GB18030 扩展区生僻字（姓名 + 正文）
    if "gb18030-rare" in dirty:
        picked = _sample(rng, max(3, n // 500), n)
        for j, i in enumerate(picked):
            rows[i][6] = RARE_NAMES[j % len(RARE_NAMES)]
            if j < 2:
                rows[i][8] = rows[i][8] + RARE_TEXT_SUFFIX

    # 8) missing-columns：缺列脏行（字段数少于表头 → E_PARSE_MISSING_COLUMN）
    if "missing-columns" in dirty:
        for i in _sample(rng, max(2, n // 600), n):
            if len(rows[i]) == len(RECORD_HEADER):
                rows[i] = rows[i][:6]

    # 9) dirty-rows：字段数多于表头（→ E_PARSE_EXTRA_COLUMN）
    if "dirty-rows" in dirty:
        for i in _sample(rng, max(2, n // 600), n):
            if len(rows[i]) == len(RECORD_HEADER):
                rows[i] = rows[i] + ["附加字段", "备注"]

    # 10) multi-header 由 main 在列名行之前插入（此处只处理数据行形态）

    return rows


# ---------------------------------------------------------------------------
# 落盘：CSV（GB18030 / UTF-8）+ XLSX（openpyxl，字节级冻结）+ manifest + README + log
# ---------------------------------------------------------------------------


def write_csv(path: pathlib.Path, rows: list[list[str]], encoding: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding=encoding, newline="") as handle:
        csv.writer(handle).writerows(rows)


def write_xlsx(path: pathlib.Path, rows: list[list[str]]) -> None:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "执行记录"
    for row in rows:
        ws.append(list(row))
    wb.properties.created = FROZEN_TS
    wb.properties.modified = FROZEN_TS
    buf = io.BytesIO()
    wb.save(buf)
    # 冻结 zip 条目时间戳并固定 core.xml 的 created / modified——
    # openpyxl 默认在保存时写入当前时刻，不冻结则同种子产物不逐字节一致。
    zin = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
    frozen = io.BytesIO()
    fixed = {
        "docProps/core.xml": re.compile(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:(?:created|modified)>)"),
    }
    with zipfile.ZipFile(frozen, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            pattern = fixed.get(info.filename)
            if pattern is not None:
                data = pattern.sub(lambda m: m.group(1) + b"2026-01-01T00:00:00Z" + m.group(2), data)
            ni = zipfile.ZipInfo(info.filename, date_time=FROZEN_ZIP_DATE)
            ni.compress_type = zipfile.ZIP_DEFLATED
            zout.writestr(ni, data)
    path.write_bytes(frozen.getvalue())


def sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_readme(
    params: dict,
    counts: dict,
    calendar_versions: dict[str, str],
    dirty: list[str],
) -> str:
    dirty_table = "\n".join(
        f"| `{name}` | {'已注入' if name in dirty else '—'} |" for name in DIRTY_FORMS
    )
    return f"""# 规模化合成病区执行数据（tests/scale/）

> **这里是合成数据，不是判定 truth。** 判定标准答案只认人工标注的金标准夹具
> （tests 下 `gold/` 目录）；本目录产物只用于性能 / 规模 / 鲁棒性验收，
> **不参与**通过判定，也不得写进金标准目录。两个目录物理分开，
> 是防「拿规则生成器造数据再拿同一套规则判」的自证循环底线。

## 生成方式（可重跑、可复现）

```
python scripts/gen_synthetic.py
```

* 固定随机种子 `--seed {params['seed']}`（`random.Random(seed)`），排序稳定，
  产物内**不含生成时刻时间戳**（xlsx 的 zip 条目与文档属性时间戳一律冻结为 2026-01-01）；
  同种子两次生成产物逐字节一致（sha256 比对，见 `tests/test_synthetic_generator.py`）。
* **不访问网络**：工作日历只用任务 17 的仓库内置离线快照
  （`build_calendar(..., offline=True)`），口径标记「{ '口径来自离线快照' }」。
* 生成耗时与产物 sha256 摘要追加写入产品目录 `logs/gen_synthetic.log`。

## 本次产物规模

| 项目 | 值 |
|------|----|
| 病区数 | {params['wards']}（{', '.join(params['ward_codes'])}） |
| 期间数 | {params['periods']}（{params['start_period']} ～ {params['end_period']}） |
| 每病区每期间目标记录数 | {params['records_per_period']} |
| 执行记录行（含注入） | {counts['record_rows']} |
| 排班行 | {counts['roster_rows']} |
| 手术行 | {counts['operation_rows']} |
| 日历口径版本 | {json.dumps(calendar_versions, ensure_ascii=False)} |

## 文件清单

| 文件 | 编码 | 说明 |
|------|------|------|
| `round_export.csv` | GB18030 | 查房 / 会诊 / 术前讨论 / 抢救 / 危急值执行记录导出（形态对齐 `tests/samples/ward_round_export.csv`：多表头可跳过、合并单元格残留可回填、坏行可逐行报错） |
| `round_export.xlsx` | xlsx | 同数据的 openpyxl 路径验证件（读取器 `_read_xlsx_rows`） |
| `duty_roster.csv` | UTF-8 | 排班表（病区编码 / 日期 / 工号 / 姓名 / 职称 / 级别 / 是否工作日 / 班次） |
| `operations.csv` | UTF-8 | 手术表（operation_no / staff_id / started_at / ended_at / is_emergency） |
| `manifest.json` | UTF-8 | 参数、计数、各产物 sha256、日历版本登记（可复现核对） |
| `README.md` | UTF-8 | 本文件 |

## 时间分布与法定假日缺口

时间戳按任务 17 快照日历分布：工作日查房密集（多数日 2 次）、普通周末稀疏、
**法定假日当天排班 `is_workday=否` 且查房记录稀疏**（2026 年覆盖：元旦 1/1–1/3、
春节 2/15–2/23、清明 4/4–4/6、劳动 5/1–5/5、端午 6/19–6/21；调休上班日
1/4、2/14、2/28、5/9 等排班 `is_workday=是`）。

## 十类脏形态开关（默认全关 = 干净数据）

| 开关 | 本次 |
|------|------|
{dirty_table}

注入位置与检出方式见 `tests/test_synthetic_generator.py`：解析级形态由
`adapters.file_drop.read_records` 检出对应 RowError 或字段特征；
`duplicate_record_id` 已由 `adapters.file_drop.read_records` 检出（同文件内重复 record_id 的
后出现行报 `E_DUPLICATE_RECORD_ID`，带行号、首条保留；独立断言见 `tests/test_merge.py`），
本目录只保证该形态确实落盘。

## 脱敏占位纪律

* 住院号一律「脱敏样例-XXXX」式占位（如 `脱敏样例-0101`），**不伪造**像真实的批次号 / 住院号组合；
* 记录编号 `SYNxxxxxx`、手术编号 `SYN-OP-xxxxxx`、医师工号 `9xxNN` 均为合成标识；
* 人名来自合成姓名池，与金标准夹具人名不重复使用。
"""


def append_log(
    log_path: pathlib.Path,
    params: dict,
    duration_s: float,
    counts: dict,
    digests: dict[str, str],
) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")
    dirty = ",".join(params["dirty"]) if params["dirty"] else "-"
    digest_text = " ".join(f"{name}={digest[:16]}" for name, digest in sorted(digests.items()))
    line = (
        f"{now} | seed={params['seed']} wards={params['wards']} periods={params['periods']} "
        f"records_per_period={params['records_per_period']} start={params['start_period']} "
        f"dirty={dirty} out={params['out']} | duration={duration_s:.2f}s | "
        f"records={counts['record_rows']} roster={counts['roster_rows']} "
        f"operations={counts['operation_rows']} | sha256 {digest_text}\n"
    )
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(line)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="规模化合成病区执行数据生成器（不访问网络）")
    parser.add_argument("--wards", type=int, default=3, help="病区数（默认 3，规模要求 ≥2）")
    parser.add_argument("--periods", type=int, default=6, help="期间数（连续月份，默认 6，规模要求 ≥6）")
    parser.add_argument(
        "--records-per-period", type=int, default=150,
        help="每病区每期间目标执行记录数（默认 150；3×6×150=2700 ≥ 2000）",
    )
    parser.add_argument("--seed", type=int, default=128, help="随机种子（默认 128，同种子可复现）")
    parser.add_argument("--start-period", default="2026-01", help="起始期间 YYYY-MM（默认 2026-01）")
    parser.add_argument("--out", default=str(REPO_ROOT / "tests" / "scale"), help="产物目录（默认 tests/scale）")
    parser.add_argument(
        "--dirty", action="append", choices=DIRTY_FORMS, default=None,
        help="脏形态开关（可重复；默认全关 = 干净数据）",
    )
    parser.add_argument("--dirty-all", action="store_true", help="打开全部十类脏形态")
    parser.add_argument("--no-log", action="store_true", help="不写 logs/gen_synthetic.log（调试用）")
    args = parser.parse_args(argv)

    if args.wards < 1 or args.periods < 1 or args.records_per_period < 1:
        parser.error("wards / periods / records-per-period 必须 ≥1")
    dirty = set(args.dirty or ())
    if args.dirty_all:
        dirty = set(DIRTY_FORMS)

    started = time.monotonic()
    rng = random.Random(args.seed)

    start = parse_start_period(args.start_period)
    periods = period_list(start, args.periods)
    wards = [f"WARD{w:02d}" for w in range(1, args.wards + 1)]

    # 日历：只用离线快照（不访问网络）。默认期间覆盖年度必须被快照覆盖，
    # 未覆盖年度回退「周一到周五」推断（生成器内已注明，口径未登记不进产物）。
    years = sorted({d.year for _, first, last in periods for d in (first, last)})
    calendar = build_calendar(years, offline=True)

    staff_by_ward = build_staff(rng, args.wards)
    record_rows = generate_records(rng, wards, periods, args.records_per_period, calendar, staff_by_ward)
    record_rows = inject_dirt(rng, record_rows, dirty, wards, staff_by_ward)
    roster_rows = generate_roster(wards, periods, calendar, staff_by_ward)
    operation_rows = generate_operations(rng, wards, periods, calendar, staff_by_ward)

    out_dir = pathlib.Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    export_path = out_dir / "round_export.csv"
    xlsx_path = out_dir / "round_export.xlsx"
    roster_path = out_dir / "duty_roster.csv"
    operations_path = out_dir / "operations.csv"
    manifest_path = out_dir / "manifest.json"
    readme_path = out_dir / "README.md"

    # multi-header：抬头 + 导出条件行置于列名行之前（真实导出的多表头形态）
    export_rows: list[list[str]] = [RECORD_HEADER] + record_rows
    if "multi-header" in dirty:
        title_rows = [
            [t.format(start=periods[0][0], end=periods[-1][0])] for t in TITLE_ROWS_TEMPLATE
        ]
        export_rows = title_rows + export_rows
    write_csv(export_path, export_rows, encoding="gb18030")
    write_xlsx(xlsx_path, export_rows)
    write_csv(roster_path, [ROSTER_HEADER] + roster_rows, encoding="utf-8")
    write_csv(operations_path, [OPERATIONS_HEADER] + operation_rows, encoding="utf-8")

    counts = {
        "record_rows": len(record_rows),
        "roster_rows": len(roster_rows),
        "operation_rows": len(operation_rows),
    }
    calendar_versions = {
        str(y): calendar.version_for(y) for y in calendar.covered_years if calendar.version_for(y)
    }
    params = {
        "seed": args.seed,
        "wards": args.wards,
        "periods": args.periods,
        "records_per_period": args.records_per_period,
        "start_period": periods[0][0],
        "end_period": periods[-1][0],
        "ward_codes": wards,
        "dirty": sorted(dirty),
        "out": str(out_dir),
    }
    manifest = {
        "generator": "scripts/gen_synthetic.py",
        "synthetic": True,
        "not_for_truth": "判定 truth 以人工标注的金标准夹具（tests 下 gold/ 目录）为准；本目录产物只用于规模 / 性能 / 鲁棒性验收",
        # manifest 不落输出目录路径（同种子不同 --out 的产物必须逐字节一致）
        "params": {k: v for k, v in params.items() if k != "out"},
        "counts": counts,
        "calendar": {
            "source": "snapshot",
            "label": "口径来自离线快照",
            "versions": calendar_versions,
        },
        "artifacts": {},
    }
    for path in (export_path, xlsx_path, roster_path, operations_path):
        manifest["artifacts"][path.name] = {
            "sha256": sha256_file(path),
            "bytes": path.stat().st_size,
        }
    manifest["artifacts"][export_path.name]["encoding"] = "gb18030"
    manifest["artifacts"][roster_path.name]["encoding"] = "utf-8"
    manifest["artifacts"][operations_path.name]["encoding"] = "utf-8"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    readme_path.write_text(
        build_readme(params, counts, calendar_versions, sorted(dirty)), encoding="utf-8"
    )

    digests = {path.name: sha256_file(path) for path in (export_path, xlsx_path, roster_path, operations_path)}
    duration_s = time.monotonic() - started
    if not args.no_log:
        append_log(REPO_ROOT / "logs" / "gen_synthetic.log", params, duration_s, counts, digests)

    print(
        f"已生成 {out_dir}：执行记录 {counts['record_rows']} 行（{args.wards} 病区 × "
        f"{args.periods} 期间）、排班 {counts['roster_rows']} 行、手术 {counts['operation_rows']} 行；"
        f"脏形态 {sorted(dirty) if dirty else '无（干净数据）'}；耗时 {duration_s:.2f}s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())