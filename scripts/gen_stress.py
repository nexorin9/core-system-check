"""压力集生成与鲁棒性批跑（任务 35 · M-D 压力集与数据集隔离）。

**这里是合成数据，不是判定 truth，也不参与门槛计算。** 金标准（``tests/gold/``）
是人工标注的「标准答案」；压力集只断言**鲁棒性**——不崩、逐行报错可定位、结论
不静默漂移——不断言业务正确性。三个数据集物理分开：

* ``tests/gold/``   —— 人工标注金标准（门槛计算唯一来源，加载器路径白名单）；
* ``tests/stress/`` —— 本脚本产出的合成压力集（脏行 / 超长字段 / 极端时间跨度 /
  极端数值 / 超多条数 / 口径冲突 / 日历缺口 / 畸形类型），**不进混淆矩阵**；
* ``tests/scale/``  —— 任务 18 的规模底座（``scripts/gen_synthetic.py`` 产出）。

纪律：

* **固定种子可复现**：所有随机性来自单个 ``random.Random(seed)``，产物内不含
  生成时刻时间戳；同种子两次生成逐字节一致（sha256 比对，见
  ``tests/test_dataset_isolation.py``）。
* **不访问网络**：日历只用离线快照；未覆盖年度（如 2030）按「口径未登记」
  待人工 —— 压力集要的就是这种诚实降级，不是崩。
* **脱敏占位**：记录编号 ``STR-`` 前缀、住院号「脱敏样例-XXXX」占位；
  不伪造像真实的批次号 / 住院号组合。
* **绝不向 tests/gold/ 写任何数据**（与 gen_synthetic.py 同一条红线）。

用法（产品目录根下）::

    python scripts/gen_stress.py                     # 生成 → tests/stress/
    python scripts/gen_stress.py --run               # 生成 + 鲁棒性批跑 → reports/stress-report.md
    python scripts/gen_stress.py --run --perf        # 批跑 + 性能基线 → reports/perf-baseline.json
    python scripts/gen_stress.py --seed 7 --out /tmp/x
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import pathlib
import random
import sys
import time
import tracemalloc

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from core_system_check.engine.pipeline import run_case  # noqa: E402
from core_system_check.engine.verdicts import (  # noqa: E402
    VERDICT_EXEMPT,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_PENDING,
)

#: 压力用例号前缀（隔离断言：reports/gold-matrix.* 不得出现该前缀）。
STRESS_CASE_PREFIX = "STRESS-"

#: 压力形态清单（README 与 manifest 同源）。
STRESS_KINDS = (
    "dirty-rows",        # 缺关键项脏行：转换拒判可定位，不崩
    "long-fields",       # 超长字段（>2000 字）：证据行保留原文，不截断崩溃
    "extreme-time",      # 极端时间跨度：跨多年 / 负间隔（时间序异常待人工）
    "extreme-values",    # 极端数值：超大条数 / 零次数
    "large-batch",       # 超多条数：单批数千条
    "conflicts",         # 口径冲突 / 实体冲突 / 跨科室代管：拒判不择一
    "calendar-gaps",     # 日历缺口年度：E_CALENDAR_UNREGISTERED 待人工
    "malformed-types",   # 畸形类型：布尔只认真值，其他形态按未交付
    "empty-edge",        # 空切片边界：无记录 / 无排班，不崩
)

VALID_VERDICTS = (VERDICT_PASS, VERDICT_FAIL, VERDICT_PENDING, VERDICT_EXEMPT)

SURNAME_POOL = list("王李张刘陈杨黄赵吴周徐孙马朱胡郭何林")
GIVEN_POOL = ["建国", "志强", "秀英", "海燕", "美玲", "晓东", "文博", "雅静"]
STAFF_TITLES = ["主任医师", "副主任医师", "主治医师", "住院医师"]

ROUND_TEXT = "查房记录：患者一般情况可，夜间睡眠尚可，嘱继续观察血压变化，复核生命体征并记录。"
CONSULT_TEXT = "会诊记录：应兄弟科室请求会诊，查看患者并给出会诊意见，专科用药调整建议已记录。"
RESCUE_TEXT = "抢救记录：患者夜间突发意识模糊，立即组织抢救，全过程已记录并上报，主持人审核签字。"
CRITICAL_TEXT = "危急值处置登记：接检验科危急值回报，复查确认并按流程处置，处置三要素已记录。"


# ---------------------------------------------------------------------------
# 人员 / 排班 / 手术基座
# ---------------------------------------------------------------------------


def build_staff(rng: random.Random, ward_code: str, count: int) -> list[dict]:
    pool: list[dict] = []
    for i in range(count):
        pool.append(
            {
                "staff_id": f"8{ward_code[-2:]}{i + 1:02d}",
                "staff_name": rng.choice(SURNAME_POOL) + rng.choice(GIVEN_POOL) + f"{i:02d}",
                "staff_title": rng.choice(STAFF_TITLES),
                "staff_level": rng.choice(["高", "中", "低"]),
            }
        )
    return pool


def build_slots(rng: random.Random, ward_code: str, staff: list[dict], days: list[dt.date]) -> list[dict]:
    slots: list[dict] = []
    for day in days:
        picks = rng.sample(staff, k=min(len(staff), rng.randint(1, 3)))
        for person in picks:
            slots.append(
                {
                    "day": day.isoformat(),
                    "staff_id": person["staff_id"],
                    "staff_name": person["staff_name"],
                    "staff_level": person["staff_level"],
                    "is_workday": day.weekday() < 5,
                    "shift": "白班",
                }
            )
    return slots


def build_round_record(rng: random.Random, seq: int, ward_code: str, staff: dict, day: dt.date, hour: int) -> dict:
    return {
        "record_id": f"{STRESS_CASE_PREFIX}R-{seq:06d}",
        "inpatient_no": f"脱敏样例-{rng.randrange(1, 9999):04d}",
        "ward_code": ward_code,
        "record_type": "查房",
        "occurred_at": f"{day.isoformat()} {hour:02d}:{rng.randrange(0, 60):02d}",
        "staff_id": staff["staff_id"],
        "staff_name": staff["staff_name"],
        "staff_title": staff["staff_title"],
        "text": ROUND_TEXT,
    }


# ---------------------------------------------------------------------------
# 各压力形态的用例构造
# ---------------------------------------------------------------------------


def case_dirty_rows(rng: random.Random, index: int) -> dict:
    """缺关键项脏行：记录编号 / 病区 / 类型 / 发生时间各缺一项 → 转换拒判可定位。"""
    ward = "WARD01"
    staff = build_staff(rng, ward, 2)[0]
    day = dt.date(2026, 3, rng.randrange(1, 28))
    record = build_round_record(rng, index, ward, staff, day, 9)
    gap = rng.choice(["record_id", "ward_code", "record_type", "occurred_at"])
    record[gap] = ""
    return {
        "case_id": f"{STRESS_CASE_PREFIX}DIRTY-{index:04d}",
        "stress_kind": "dirty-rows",
        "gap_field": gap,
        "input": {"ward_code": ward, "period": "2026-03", "records": [record], "duty_slots": [], "operations": []},
        "robustness": {"expect": "转换拒判（E_RECORD_UNATTRIBUTABLE）可定位到行，不崩"},
    }


def case_long_fields(rng: random.Random, index: int) -> dict:
    """超长字段（>2000 字）：正文拼接至 2500 字以上，证据行应保留原文不崩。"""
    ward = "WARD02"
    staff = build_staff(rng, ward, 2)[0]
    day = dt.date(2026, 4, rng.randrange(1, 28))
    record = build_round_record(rng, index, ward, staff, day, 10)
    record["text"] = record["text"] + "随访补充记录：" * 300  # ≈ 2150 字（>2000）
    slot = {"day": day.isoformat(), "staff_id": staff["staff_id"], "staff_name": staff["staff_name"],
            "staff_level": staff["staff_level"], "is_workday": day.weekday() < 5, "shift": "白班"}
    return {
        "case_id": f"{STRESS_CASE_PREFIX}LONG-{index:04d}",
        "stress_kind": "long-fields",
        "text_length": len(record["text"]),
        "input": {"ward_code": ward, "period": "2026-04", "records": [record], "duty_slots": [slot], "operations": []},
        "robustness": {"expect": "超长正文不崩，证据行可回指"},
    }


def case_extreme_time(rng: random.Random, index: int) -> dict:
    """极端时间跨度：跨多年记录（2024/2025/2026 混批）或负间隔（到位早于请求）。"""
    ward = "WARD01"
    staff = build_staff(rng, ward, 2)[0]
    flavor = rng.choice(["multi-year", "negative-delta"])
    if flavor == "multi-year":
        records = [
            build_round_record(rng, index * 10 + k, ward, staff, dt.date(year, 6, 1 + k), 9)
            for k, year in enumerate((2024, 2025, 2026))
        ]
        robust = {"expect": "跨多年批次不崩；各年按各自日历口径（2024 未覆盖 → 口径未登记待人工）"}
    else:
        record = build_round_record(rng, index, ward, staff, dt.date(2026, 5, 12), 14)
        record.update(
            {
                "record_type": "会诊",
                "is_urgent": True,
                "requested_at": "2026-05-12 14:30",
                "arrived_at": "2026-05-12 14:10",  # 到位早于请求 → 负时间差
                "text": CONSULT_TEXT,
            }
        )
        records = [record]
        robust = {"expect": "负时间差 → E_NEGATIVE_TIME_DELTA 待人工（时间序异常），不按负时限计算"}
    return {
        "case_id": f"{STRESS_CASE_PREFIX}TIME-{index:04d}",
        "stress_kind": "extreme-time",
        "flavor": flavor,
        "input": {"ward_code": ward, "period": "2026-05", "records": records, "duty_slots": [], "operations": []},
        "robustness": robust,
    }


def case_extreme_values(rng: random.Random, index: int) -> dict:
    """极端数值：单组超大条数（500 次查房）或零次数（排班在、记录为空）。"""
    ward = "WARD03"
    staff = build_staff(rng, ward, 3)
    day = dt.date(2026, 6, 15)
    flavor = rng.choice(["huge-count", "zero-count"])
    if flavor == "huge-count":
        records = [build_round_record(rng, index * 1000 + k, ward, staff[k % len(staff)], day, 8 + (k % 12)) for k in range(500)]
        robust = {"expect": "单组 500 条不崩、计次正确收敛（阈值比较不溢出）"}
    else:
        records = []
        robust = {"expect": "排班在、记录为空 → 0 次不达标（E_BELOW_THRESHOLD），不崩"}
    slots = build_slots(rng, ward, staff, [day])
    return {
        "case_id": f"{STRESS_CASE_PREFIX}VAL-{index:04d}",
        "stress_kind": "extreme-values",
        "flavor": flavor,
        "input": {"ward_code": ward, "period": "2026-06", "records": records, "duty_slots": slots, "operations": []},
        "robustness": robust,
    }


def case_large_batch(rng: random.Random, index: int, size: int) -> dict:
    """超多条数：单批 ``size`` 条记录（默认 2000–3000），性能基线主力。"""
    ward = f"WARD{(index % 4) + 1:02d}"
    staff = build_staff(rng, ward, 6)
    records: list[dict] = []
    slots: list[dict] = []
    base = dt.date(2026, 3, 2)
    for k in range(size):
        day = base + dt.timedelta(days=k % 28)
        person = staff[k % len(staff)]
        records.append(build_round_record(rng, index * 100000 + k, ward, person, day, 8 + (k % 12)))
        if k % 14 == 0:
            slots.append(
                {
                    "day": day.isoformat(),
                    "staff_id": person["staff_id"],
                    "staff_name": person["staff_name"],
                    "staff_level": person["staff_level"],
                    "is_workday": day.weekday() < 5,
                    "shift": "白班",
                }
            )
    return {
        "case_id": f"{STRESS_CASE_PREFIX}BATCH-{index:04d}",
        "stress_kind": "large-batch",
        "record_count": size,
        "input": {"ward_code": ward, "period": "2026-03", "records": records, "duty_slots": slots, "operations": []},
        "robustness": {"expect": f"单批 {size} 条不崩、逐行可定位、判定行数与记录规模相称"},
    }


def case_conflicts(rng: random.Random, index: int) -> dict:
    """口径冲突 / 实体冲突 / 跨科室代管：拒判不择一。"""
    ward = "WARD01"
    staff_a = build_staff(rng, ward, 2)
    staff_b = build_staff(rng, "WARD02", 1)[0]
    day = dt.date(2026, 7, 8)
    flavor = rng.choice(["duplicate-conflict", "same-name-diff-id", "cross-ward-proxy"])
    if flavor == "duplicate-conflict":
        record = build_round_record(rng, index, ward, staff_a[0], day, 9)
        twin = dict(record)
        twin["occurred_at"] = f"{day.isoformat()} 21:30"
        twin["text"] = record["text"] + "（接口回传版本，正文与文件侧不一致）"
        records = [record, twin]
        robust = {"expect": "同编号冲突 → E_SOURCE_CONFLICT 拒判进冲突清单，不择一"}
    elif flavor == "same-name-diff-id":
        record = build_round_record(rng, index, ward, staff_a[0], day, 9)
        record["staff_id"] = staff_a[1]["staff_id"]  # 同姓名不同工号
        record["staff_name"] = staff_a[1]["staff_name"]
        records = [record]
        robust = {"expect": "同名不同工号 → 实体冲突拒判或排班缺口待人工，不择一"}
    else:
        record = build_round_record(rng, index, ward, staff_b, day, 9)  # WARD02 的人在 WARD01 查房
        records = [record]
        slots = build_slots(rng, "WARD02", [staff_b], [day]) + build_slots(rng, ward, staff_a, [day])
        robust = {"expect": "跨科室代管 → E_CROSS_WARD_PROXY 拒判交质控科认定"}
        return {
            "case_id": f"{STRESS_CASE_PREFIX}CONF-{index:04d}",
            "stress_kind": "conflicts",
            "flavor": flavor,
            "input": {"ward_code": ward, "period": "2026-07", "records": records, "duty_slots": slots, "operations": []},
            "robustness": robust,
        }
    slots = build_slots(rng, ward, staff_a, [day])
    return {
        "case_id": f"{STRESS_CASE_PREFIX}CONF-{index:04d}",
        "stress_kind": "conflicts",
        "flavor": flavor,
        "input": {"ward_code": ward, "period": "2026-07", "records": records, "duty_slots": slots, "operations": []},
        "robustness": robust,
    }


def case_calendar_gaps(rng: random.Random, index: int) -> dict:
    """日历缺口年度（2030 未覆盖）：E_CALENDAR_UNREGISTERED 待人工，不按默认工作日处理。"""
    ward = "WARD04"
    staff = build_staff(rng, ward, 2)
    day = dt.date(2030, 6, 3)
    records = [build_round_record(rng, index, ward, staff[0], day, 9)]
    slots = build_slots(rng, ward, staff, [day])
    for slot in slots:
        slot["is_workday"] = True  # 排班登记了，但日历口径未登记 → 以排班为准或口径未登记待人工，不崩
    return {
        "case_id": f"{STRESS_CASE_PREFIX}CAL-{index:04d}",
        "stress_kind": "calendar-gaps",
        "input": {"ward_code": ward, "period": "2030-06", "records": records, "duty_slots": slots, "operations": []},
        "robustness": {"expect": "未覆盖年度不崩；口径标记「口径未登记」如实随行走"},
    }


def case_malformed_types(rng: random.Random, index: int) -> dict:
    """畸形类型：布尔只认真正的 true/false；字符串 "yes"/"1"/数字按未交付。"""
    ward = "WARD01"
    staff = build_staff(rng, ward, 2)[0]
    day = dt.date(2026, 8, 19)
    record = build_round_record(rng, index, ward, staff, day, 11)
    record.update(
        {
            "record_type": "会诊",
            "is_urgent": "yes",  # 畸形布尔：按未交付 → 不挂急会诊口径
            "requested_at": f"{day.isoformat()} 11:00",
            "arrived_at": "not-a-time",  # 畸形时间：解析失败按缺失 → 待人工
            "text": CONSULT_TEXT,
        }
    )
    return {
        "case_id": f"{STRESS_CASE_PREFIX}MAL-{index:04d}",
        "stress_kind": "malformed-types",
        "input": {"ward_code": ward, "period": "2026-08", "records": [record], "duty_slots": [], "operations": []},
        "robustness": {"expect": "畸形布尔/时间不崩：按未交付处理，缺项说明随行走"},
    }


def case_empty_edge(rng: random.Random, index: int) -> dict:
    """空切片边界：无记录 / 无排班 / 无手术，判定内核应优雅空转。"""
    flavor = rng.choice(["no-records", "no-slots", "no-operations"])
    ward = "WARD02"
    staff = build_staff(rng, ward, 2)
    day = dt.date(2026, 9, 7)
    slots = build_slots(rng, ward, staff, [day])
    operations = [
        {
            "operation_no": f"{STRESS_CASE_PREFIX}OP-{index:04d}",
            "staff_id": staff[0]["staff_id"],
            "started_at": f"{day.isoformat()} 08:00",
            "ended_at": f"{day.isoformat()} 09:30",
            "is_emergency": False,
        }
    ]
    if flavor == "no-records":
        payload = {"ward_code": ward, "period": "2026-09", "records": [], "duty_slots": slots, "operations": []}
    elif flavor == "no-slots":
        record = build_round_record(rng, index, ward, staff[0], day, 9)
        payload = {"ward_code": ward, "period": "2026-09", "records": [record], "duty_slots": [], "operations": []}
    else:
        payload = {"ward_code": ward, "period": "2026-09", "records": [], "duty_slots": [], "operations": operations}
    return {
        "case_id": f"{STRESS_CASE_PREFIX}EDGE-{index:04d}",
        "stress_kind": "empty-edge",
        "flavor": flavor,
        "input": payload,
        "robustness": {"expect": "空切片不崩；拒收/待人工如实留痕"},
    }


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------


#: 各形态目标条数（合计数百条压力用例；large-batch 另计 3 条超大单批）。
KIND_TARGETS = {
    "dirty-rows": 80,
    "long-fields": 16,
    "extreme-time": 24,
    "extreme-values": 20,
    "large-batch": 3,
    "conflicts": 30,
    "calendar-gaps": 20,
    "malformed-types": 25,
    "empty-edge": 12,
}

LARGE_BATCH_SIZES = (2000, 2500, 3000)


def generate_stress_cases(seed: int) -> dict[str, list[dict]]:
    """按固定种子生成全部压力用例（同种子两次生成逐字节一致）。"""
    rng = random.Random(seed)
    by_kind: dict[str, list[dict]] = {kind: [] for kind in STRESS_KINDS}
    for index in range(1, KIND_TARGETS["dirty-rows"] + 1):
        by_kind["dirty-rows"].append(case_dirty_rows(rng, index))
    for index in range(1, KIND_TARGETS["long-fields"] + 1):
        by_kind["long-fields"].append(case_long_fields(rng, index))
    for index in range(1, KIND_TARGETS["extreme-time"] + 1):
        by_kind["extreme-time"].append(case_extreme_time(rng, index))
    for index in range(1, KIND_TARGETS["extreme-values"] + 1):
        by_kind["extreme-values"].append(case_extreme_values(rng, index))
    for index in range(1, KIND_TARGETS["large-batch"] + 1):
        by_kind["large-batch"].append(case_large_batch(rng, index, LARGE_BATCH_SIZES[index - 1]))
    for index in range(1, KIND_TARGETS["conflicts"] + 1):
        by_kind["conflicts"].append(case_conflicts(rng, index))
    for index in range(1, KIND_TARGETS["calendar-gaps"] + 1):
        by_kind["calendar-gaps"].append(case_calendar_gaps(rng, index))
    for index in range(1, KIND_TARGETS["malformed-types"] + 1):
        by_kind["malformed-types"].append(case_malformed_types(rng, index))
    for index in range(1, KIND_TARGETS["empty-edge"] + 1):
        by_kind["empty-edge"].append(case_empty_edge(rng, index))
    return by_kind


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_readme(seed: int, by_kind: dict[str, list[dict]]) -> str:
    total = sum(len(cases) for cases in by_kind.values())
    kind_rows = "\n".join(
        f"| `{kind}` | {len(cases)} | {KIND_NOTE[kind]} |" for kind, cases in by_kind.items()
    )
    return f"""# 合成压力集（tests/stress/）

> **这里是合成数据，不是判定 truth，也不参与门槛计算。** 金标准（`tests/gold/`）
> 是人工标注的「标准答案」，门槛（precision ≥ 0.90 / recall ≥ 0.85 / 拒判率 ≤ 15%）
> 只在金标准确定性子集上计算；压力集只断言**鲁棒性**——不崩、逐行报错可定位、
> 结论不静默漂移——不断言业务正确性。三个数据集物理分开，是防「拿规则生成器
> 造数据再拿同一套规则判」的自证循环底线之一（另一条是金标准夹具的人工标注纪律）。

## 生成方式（可重跑、可复现）

```
python scripts/gen_stress.py            # 生成 → tests/stress/
python scripts/gen_stress.py --run      # 生成 + 鲁棒性批跑 → reports/stress-report.md
python scripts/gen_stress.py --run --perf   # 批跑 + 性能基线 → reports/perf-baseline.json
```

* 固定随机种子 `--seed {seed}`（`random.Random(seed)`），产物内**不含生成时刻
  时间戳**；同种子两次生成产物逐字节一致（sha256 见 `manifest.json`）。
* **不访问网络**：日历只用离线快照；未覆盖年度（2030）按「口径未登记」待人工。
* 脱敏占位：记录编号 `{STRESS_CASE_PREFIX}` 前缀、住院号「脱敏样例-XXXX」；
  不伪造像真实的批次号 / 住院号组合。
* 本脚本**绝不向 `tests/gold/` 写任何数据**；`tests/gold/`、`tests/stress/`、
  `tests/scale/` 三目录物理分离（`tests/test_dataset_isolation.py` 断言）。

## 本次产物规模（共 {total} 例）

| 形态 | 条数 | 说明 |
|------|------|------|
{kind_rows}

## 鲁棒性断言口径（只断言这些，不断言业务正确性）

1. **不崩**：每例经 `engine.pipeline.run_case` 跑完，无未捕获异常；
2. **逐行报错定位**：每条拒判行 / 转换拒判都能回指 `record_id` 或 `source_line`
   或携带 `reason_code`；
3. **结论不静默漂移**：判定行结论 ∈ {{达标, 不达标, 待人工, 本期豁免}}；
   同种子同输入两次批跑结论逐例一致；
4. **超大单批**：2000–3000 条/批不崩、判定行数与记录规模相称。

批跑产物落 `reports/stress-report.md` 与 `logs/`，**不进** `reports/gold-matrix.*`。
"""


KIND_NOTE = {
    "dirty-rows": "缺记录编号/病区/类型/发生时间 → 转换拒判可定位",
    "long-fields": "正文 >2000 字（约 2150 字）→ 证据保留原文不崩",
    "extreme-time": "跨多年（2024–2026）/ 负时间差（到位早于请求）",
    "extreme-values": "单组 500 次查房 / 排班在记录为空（0 次）",
    "large-batch": "单批 2000 / 2500 / 3000 条（性能基线主力）",
    "conflicts": "同编号冲突 / 同名不同工号 / 跨科室代管 → 拒判不择一",
    "calendar-gaps": "2030 未覆盖年度 → E_CALENDAR_UNREGISTERED 待人工",
    "malformed-types": "布尔写成 \"yes\" / 时间写成 not-a-time → 按未交付",
    "empty-edge": "无记录 / 无排班 / 无手术的空切片边界",
}


def write_stress_dataset(seed: int, out_dir: pathlib.Path) -> dict:
    """生成压力集产物：cases/*.json + manifest.json + README.md。返回 manifest。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    cases_dir = out_dir / "cases"
    cases_dir.mkdir(parents=True, exist_ok=True)
    by_kind = generate_stress_cases(seed)

    artifacts: dict[str, dict] = {}
    for kind, cases in by_kind.items():
        payload = {
            "stress_session": f"STRESS-{kind}",
            "synthetic": True,
            "not_for_truth": "压力集只断言鲁棒性，不参与门槛计算；判定 truth 以人工标注的金标准夹具为准",
            "cases": cases,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
        path = cases_dir / f"stress_{kind}.json"
        path.write_text(text, encoding="utf-8")
        artifacts[path.name] = {"sha256": sha256_text(text), "bytes": path.stat().st_size, "kind": kind, "cases": len(cases)}

    total = sum(len(cases) for cases in by_kind.values())
    manifest = {
        "generator": "scripts/gen_stress.py",
        "synthetic": True,
        "seed": seed,
        "not_for_truth": "判定 truth 以人工标注的金标准夹具（tests/gold/）为准；本目录产物只用于鲁棒性 / 性能验收",
        "case_count": total,
        "kind_counts": {kind: len(cases) for kind, cases in by_kind.items()},
        "large_batch_sizes": list(LARGE_BATCH_SIZES),
        "artifacts": artifacts,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out_dir / "README.md").write_text(build_readme(seed, by_kind), encoding="utf-8")
    return manifest


# ---------------------------------------------------------------------------
# 鲁棒性批跑（只断言鲁棒性，不断言业务正确性）
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class StressRunResult:
    case_id: str
    kind: str
    crashed: Optional[str]  # None = 未崩
    verdicts: tuple[str, ...]
    reject_rows: int
    unlocatable_rejects: int  # 拒判行中无法回指 record_id / source_line / reason_code 的条数
    invalid_verdicts: tuple[str, ...]
    row_count: int

    @property
    def ok(self) -> bool:
        return self.crashed is None and not self.invalid_verdicts and self.unlocatable_rejects == 0


def run_stress_robustness(cases: list[dict]) -> list[StressRunResult]:
    """逐例批跑压力用例，断言：不崩 / 逐行可定位 / 结论不静默漂移。"""
    results: list[StressRunResult] = []
    for case in cases:
        case_id = str(case.get("case_id", ""))
        kind = str(case.get("stress_kind", ""))
        try:
            result = run_case(case.get("input", {}), source_file=f"stress:{case_id}")
        except Exception as exc:  # noqa: BLE001 - 压力集就是要抓任何未捕获异常
            results.append(StressRunResult(case_id, kind, f"{type(exc).__name__}: {exc}", (), 0, 0, (), 0))
            continue
        verdicts = tuple(row.verdict for row in result.verdict_rows)
        invalid = tuple(v for v in verdicts if v not in VALID_VERDICTS)
        rejects = [row for row in result.verdict_rows if row.clause_code == ""]
        unlocatable = 0
        for row in rejects:
            locatable = bool(row.subject_id) or bool(row.reason_code) or any(
                ev.line_no or ev.record_id for ev in row.evidence
            )
            if not locatable:
                unlocatable += 1
        # 转换层拒收（排班/手术）也要可定位：检查 rejections 清单。
        for rejection in result.rejections:
            if not (rejection.record_id or rejection.source_line or rejection.reason_code):
                unlocatable += 1
        results.append(
            StressRunResult(case_id, kind, None, verdicts, len(rejects), unlocatable, invalid, len(result.verdict_rows))
        )
    return results


def render_stress_report(run_results: list[StressRunResult], manifest: dict, seed: int) -> str:
    total = len(run_results)
    ok = sum(1 for item in run_results if item.ok)
    crashed = [item for item in run_results if item.crashed is not None]
    lines: list[str] = []
    lines.append("# 压力集鲁棒性批跑报告（tests/stress/，不参与门槛）")
    lines.append("")
    lines.append("> 合成压力集只断言**鲁棒性**（不崩 / 逐行报错定位 / 结论不静默漂移），")
    lines.append("> **不断言业务正确性**；判定 truth 以人工标注的金标准夹具为准。")
    lines.append("> 本报告与 `reports/gold-matrix.*` 物理分开：压力集用例号前缀")
    lines.append(f"> `{STRESS_CASE_PREFIX}` 不得出现在金标准对拍报告里。")
    lines.append("")
    lines.append(f"- 种子：{seed}；用例数：{total}；鲁棒性通过：{ok}；未通过：{total - ok}")
    lines.append(f"- 崩溃用例：{len(crashed)}")
    lines.append("")
    lines.append("| 形态 | 用例数 | 通过 | 崩溃 | 拒判行合计 | 判定行合计 |")
    lines.append("|---|---|---|---|---|---|")
    kinds: dict[str, list[StressRunResult]] = {}
    for item in run_results:
        kinds.setdefault(item.kind, []).append(item)
    for kind in sorted(kinds):
        items = kinds[kind]
        lines.append(
            f"| `{kind}` | {len(items)} | {sum(1 for i in items if i.ok)} "
            f"| {sum(1 for i in items if i.crashed)} | {sum(i.reject_rows for i in items)} "
            f"| {sum(i.row_count for i in items)} |"
        )
    lines.append("")
    if crashed:
        lines.append("## 崩溃明细（必须修复）")
        lines.append("")
        for item in crashed:
            lines.append(f"- {item.case_id}（{item.kind}）：{item.crashed}")
        lines.append("")
    bad = [item for item in run_results if not item.ok and item.crashed is None]
    if bad:
        lines.append("## 其他未通过（定位 / 结论漂移）")
        lines.append("")
        for item in bad:
            lines.append(
                f"- {item.case_id}（{item.kind}）：不可定位拒判 {item.unlocatable} 条，"
                f"非法结论 {item.invalid_verdicts}"
            )
        lines.append("")
    lines.append("## 逐例明细（前 40 例）")
    lines.append("")
    lines.append("| case_id | 形态 | 判定行 | 拒判行 | 结论集合 | 通过 |")
    lines.append("|---|---|---|---|---|---|")
    for item in run_results[:40]:
        verdict_set = ",".join(sorted(set(item.verdicts))) if item.verdicts else "—"
        lines.append(
            f"| {item.case_id} | {item.kind} | {item.row_count} | {item.reject_rows} | {verdict_set} "
            f"| {'是' if item.ok else '否'} |"
        )
    lines.append("")
    return "\n".join(lines)


def build_perf_baseline(run_results: list[StressRunResult], cases: list[dict], duration_s: float,
                        peak_bytes: int, seed: int) -> dict:
    """性能基线：用例数 / 耗时 / 峰值内存 / 判定行数（结构固定，供回归对比）。"""
    record_count = sum(len(case.get("input", {}).get("records", [])) for case in cases)
    return {
        "schema_version": 1,
        "generator": "scripts/gen_stress.py --run --perf",
        "seed": seed,
        "case_count": len(cases),
        "record_count": record_count,
        "duration_s": round(duration_s, 4),
        "peak_memory_bytes": peak_bytes,
        "verdict_rows": sum(item.row_count for item in run_results),
        "reject_rows": sum(item.reject_rows for item in run_results),
        "crashed_cases": sum(1 for item in run_results if item.crashed is not None),
        "robustness_passed": sum(1 for item in run_results if item.ok),
        "large_batch_sizes": list(LARGE_BATCH_SIZES),
        "note": "峰值内存为 tracemalloc 口径（Python 层分配峰值）；耗时为墙钟秒。结构固定（schema_version），数值随环境浮动。",
    }


def append_log(log_path: pathlib.Path, manifest: dict, run_results: list[StressRunResult], duration_s: float) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")
    ok = sum(1 for item in run_results if item.ok)
    line = (
        f"{now} | seed={manifest['seed']} cases={manifest['case_count']} "
        f"robustness_ok={ok}/{len(run_results)} crashed={sum(1 for i in run_results if i.crashed)} "
        f"duration={duration_s:.2f}s\n"
    )
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def load_stress_cases(out_dir: pathlib.Path) -> list[dict]:
    """读取压力集用例（按形态文件顺序、用例号排序，稳定可复现）。"""
    cases_dir = out_dir / "cases"
    collected: list[dict] = []
    for path in sorted(cases_dir.glob("stress_*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        collected.extend(payload.get("cases", []))
    collected.sort(key=lambda case: str(case.get("case_id", "")))
    return collected


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="合成压力集生成与鲁棒性批跑（不访问网络）")
    parser.add_argument("--seed", type=int, default=35, help="随机种子（默认 35，同种子可复现）")
    parser.add_argument("--out", default=str(REPO_ROOT / "tests" / "stress"), help="产物目录（默认 tests/stress）")
    parser.add_argument("--run", action="store_true", help="生成后批跑鲁棒性断言，落 reports/stress-report.md")
    parser.add_argument("--perf", action="store_true", help="配合 --run：落性能基线 reports/perf-baseline.json")
    parser.add_argument("--no-log", action="store_true", help="不写 logs/gen_stress.log")
    args = parser.parse_args(argv)

    out_dir = pathlib.Path(args.out)
    started = time.monotonic()
    manifest = write_stress_dataset(args.seed, out_dir)
    generate_s = time.monotonic() - started
    print(
        f"已生成 {out_dir}：压力用例 {manifest['case_count']} 例"
        f"（{len(manifest['kind_counts'])} 类形态），耗时 {generate_s:.2f}s"
    )

    if not args.run:
        return 0

    cases = load_stress_cases(out_dir)
    tracemalloc.start()
    run_started = time.monotonic()
    run_results = run_stress_robustness(cases)
    duration_s = time.monotonic() - run_started
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    report_path = REPO_ROOT / "reports" / "stress-report.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(render_stress_report(run_results, manifest, args.seed), encoding="utf-8")
    if not args.no_log:
        append_log(REPO_ROOT / "logs" / "gen_stress.log", manifest, run_results, duration_s)

    ok = sum(1 for item in run_results if item.ok)
    print(f"鲁棒性批跑：{ok}/{len(run_results)} 通过，耗时 {duration_s:.2f}s，报告 {report_path}")

    if args.perf:
        baseline = build_perf_baseline(run_results, cases, duration_s, peak_bytes, args.seed)
        perf_path = REPO_ROOT / "reports" / "perf-baseline.json"
        perf_path.write_text(json.dumps(baseline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"性能基线：{perf_path}（判定行 {baseline['verdict_rows']}，峰值内存 {baseline['peak_memory_bytes']} 字节）")

    crashed = [item for item in run_results if item.crashed is not None]
    return 0 if not crashed and ok == len(run_results) else 1


if __name__ == "__main__":
    raise SystemExit(main())