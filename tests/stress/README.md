# 合成压力集（tests/stress/）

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

* 固定随机种子 `--seed 35`（`random.Random(seed)`），产物内**不含生成时刻
  时间戳**；同种子两次生成产物逐字节一致（sha256 见 `manifest.json`）。
* **不访问网络**：日历只用离线快照；未覆盖年度（2030）按「口径未登记」待人工。
* 脱敏占位：记录编号 `STRESS-` 前缀、住院号「脱敏样例-XXXX」；
  不伪造像真实的批次号 / 住院号组合。
* 本脚本**绝不向 `tests/gold/` 写任何数据**；`tests/gold/`、`tests/stress/`、
  `tests/scale/` 三目录物理分离（`tests/test_dataset_isolation.py` 断言）。

## 本次产物规模（共 230 例）

| 形态 | 条数 | 说明 |
|------|------|------|
| `dirty-rows` | 80 | 缺记录编号/病区/类型/发生时间 → 转换拒判可定位 |
| `long-fields` | 16 | 正文 >2000 字（约 2150 字）→ 证据保留原文不崩 |
| `extreme-time` | 24 | 跨多年（2024–2026）/ 负时间差（到位早于请求） |
| `extreme-values` | 20 | 单组 500 次查房 / 排班在记录为空（0 次） |
| `large-batch` | 3 | 单批 2000 / 2500 / 3000 条（性能基线主力） |
| `conflicts` | 30 | 同编号冲突 / 同名不同工号 / 跨科室代管 → 拒判不择一 |
| `calendar-gaps` | 20 | 2030 未覆盖年度 → E_CALENDAR_UNREGISTERED 待人工 |
| `malformed-types` | 25 | 布尔写成 "yes" / 时间写成 not-a-time → 按未交付 |
| `empty-edge` | 12 | 无记录 / 无排班 / 无手术的空切片边界 |

## 鲁棒性断言口径（只断言这些，不断言业务正确性）

1. **不崩**：每例经 `engine.pipeline.run_case` 跑完，无未捕获异常；
2. **逐行报错定位**：每条拒判行 / 转换拒判都能回指 `record_id` 或 `source_line`
   或携带 `reason_code`；
3. **结论不静默漂移**：判定行结论 ∈ {达标, 不达标, 待人工, 本期豁免}；
   同种子同输入两次批跑结论逐例一致；
4. **超大单批**：2000–3000 条/批不崩、判定行数与记录规模相称。

批跑产物落 `reports/stress-report.md` 与 `logs/`，**不进** `reports/gold-matrix.*`。
