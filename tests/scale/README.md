# 规模化合成病区执行数据（tests/scale/）

> **这里是合成数据，不是判定 truth。** 判定标准答案只认人工标注的金标准夹具
> （tests 下 `gold/` 目录）；本目录产物只用于性能 / 规模 / 鲁棒性验收，
> **不参与**通过判定，也不得写进金标准目录。两个目录物理分开，
> 是防「拿规则生成器造数据再拿同一套规则判」的自证循环底线。

## 生成方式（可重跑、可复现）

```
python scripts/gen_synthetic.py
```

* 固定随机种子 `--seed 128`（`random.Random(seed)`），排序稳定，
  产物内**不含生成时刻时间戳**（xlsx 的 zip 条目与文档属性时间戳一律冻结为 2026-01-01）；
  同种子两次生成产物逐字节一致（sha256 比对，见 `tests/test_synthetic_generator.py`）。
* **不访问网络**：工作日历只用任务 17 的仓库内置离线快照
  （`build_calendar(..., offline=True)`），口径标记「口径来自离线快照」。
* 生成耗时与产物 sha256 摘要追加写入产品目录 `logs/gen_synthetic.log`。

## 本次产物规模

| 项目 | 值 |
|------|----|
| 病区数 | 3（WARD01, WARD02, WARD03） |
| 期间数 | 6（2026-01 ～ 2026-06） |
| 每病区每期间目标记录数 | 150 |
| 执行记录行（含注入） | 2700 |
| 排班行 | 1263 |
| 手术行 | 159 |
| 日历口径版本 | {"2026": "cal-2026-f18e1cff"} |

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
| `multi-header` | — |
| `merged-cells` | — |
| `gb18030-rare` | — |
| `empty-values` | — |
| `long-fields` | — |
| `missing-columns` | — |
| `dirty-rows` | — |
| `hour-only-timestamps` | — |
| `duplicate-record-id` | — |
| `cross-ward-proxy` | — |

注入位置与检出方式见 `tests/test_synthetic_generator.py`：解析级形态由
`adapters.file_drop.read_records` 检出对应 RowError 或字段特征；
`duplicate_record_id` 已由 `adapters.file_drop.read_records` 检出（同文件内重复 record_id 的
后出现行报 `E_DUPLICATE_RECORD_ID`，带行号、首条保留；独立断言见 `tests/test_merge.py`），
本目录只保证该形态确实落盘。

## 脱敏占位纪律

* 住院号一律「脱敏样例-XXXX」式占位（如 `脱敏样例-0101`），**不伪造**像真实的批次号 / 住院号组合；
* 记录编号 `SYNxxxxxx`、手术编号 `SYN-OP-xxxxxx`、医师工号 `9xxNN` 均为合成标识；
* 人名来自合成姓名池，与金标准夹具人名不重复使用。
