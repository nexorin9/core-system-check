# 输出样例（按产物分节）

> 全部样例来自真实运行（`tests/samples/ward_round_export.csv` 脱敏样例 + `tests/scale/` 合成规模数据），非手写示意。运行命令见 [cli.md](cli.md)。

## 1. `check` 终端输出

```
来源文件：tests/samples/ward_round_export.csv（gb18030）
读取行数：19｜可用记录：13｜解析失败：3 行
条款数：14｜判定行数：28｜规则集版本：v1-425f19f3-cal-2026-f18e1cff-lvl-v1
工作日历：2026 年度口径已登记（来源见底稿）
  CS-R01：达标 3／不达标 4／待人工 3｜达成率 43%（分母只计已判定 7 条）
  CS-R02：达标 1／不达标 0／待人工 2｜达成率 100%（分母只计已判定 1 条）
  CS-R03：达标 1／不达标 0／待人工 0｜达成率 100%（分母只计已判定 1 条）
  CS-R04：达标 1／不达标 0／待人工 0｜达成率 100%（分母只计已判定 1 条）
  CS-R14：达标 0／不达标 0／待人工 13｜达成率 0%（分母只计已判定 0 条）
[降级] 语义通道未配置：CS-R14 全部待人工（降级批，不产出任何自动结论）
[降级] 处置：配置 MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME 后重跑；降级期间 CS-R01–R13 照常出结论（部分降级批）
底稿：out/verdicts.csv
错误清单：out/parse_errors.csv
解析失败行（逐行带行号，未丢弃）：
  第 15 行 [E_PARSE_EMPTY_FIELD] 记录编号为空
  第 16 行 [E_PARSE_MISSING_COLUMN] 字段数少于表头列数（表头 9 列，实际 4 列）
  第 17 行 [E_PARSE_BAD_TIME] 无法解析时间「2026-03-04 上午」
```

## 2. 《本批核查底稿》（`export` 产物：csv + xlsx）

`out/核查底稿.csv` 与 `out/核查底稿.xlsx`（sheet「核查底稿」冻结首行粘性表头、观察次数列右对齐；豁免行在 xlsx 独立 sheet「本期豁免」、csv 分区注释行之后）。列含：条款号 / 依据文号 / 依据条款 / 依据条文摘要 / 病区编码 / 医师工号 / 医师姓名 / 日期 / 是否工作日 / 结论 / 原因码 / 观察次数 / 阈值 / 可否自动整改 / 证据行号 / 证据原文 / 算子参数 / 判定路径 / 条款达成率 / 规则集版本 / 来源文件 / 分母口径说明 / 豁免理由 / 确认人 / 确认时间 / 记录编号 / 住院号（脱敏）。

每行可回指原始记录（`证据行号` 指回源文件行号）。片段（脱敏样例数据）：

| 条款号 | 医师 | 日期 | 结论 | 原因码 | 观察次数 / 阈值 | 证据行号 | 判定路径 |
|---|---|---|---|---|---|---|---|
| CS-R01 | 合成 | 2026-03-02 | 达标 | — | 2 / 2 | 5;6 | 解析 → 实体绑定 → 规则 |
| CS-R01 | 合成 | 2026-03-03 | 不达标 | E_BELOW_THRESHOLD | 0 / 2 | 4（排班行） | 解析 → 实体绑定 → 规则 |
| CS-R03 | 合成 | 2026-03-02 | 达标 | — | 2 / 2 | 5;6 | 解析 → 实体绑定 → 规则 |
| CS-R14 | 合成 | 2026-03-04 | 待人工 | E_SEMANTIC_UNAVAILABLE | — | 10 | 解析 → 实体绑定 → 语义 |

## 3. 解析错误清单（`out/parse_errors.csv`）

坏行逐行带行号与错误码，**不静默丢弃**；该行不参与判定但计入批次摘要「解析失败 N 行」。

```
来源文件,行号,错误码,错误说明,原始行
tests/samples/ward_round_export.csv,15,E_PARSE_EMPTY_FIELD,记录编号为空,…
tests/samples/ward_round_export.csv,16,E_PARSE_MISSING_COLUMN,字段数少于表头列数（表头 9 列，实际 4 列）,…
tests/samples/ward_round_export.csv,17,E_PARSE_BAD_TIME,无法解析时间「2026-03-04 上午」,…
```

## 4. `stats` 条款级统计（状态库 2 批 7066 判定行实测）

```
=== 条款级统计（M-F） ===
批次范围：2 批｜判定行 7066 行｜病区 1 个｜期间 2 个
① 条款级达成率排行（最常被违反在前）：
  CS-R01：不达标 1040／达标 47／待人工 317｜达成率 4%（分母只计已判定 1087 条）
  CS-R12：不达标 529／达标 0／待人工 0｜达成率 0%（分母只计已判定 529 条）
  CS-R02：不达标 169／达标 15／待人工 316｜达成率 8%（分母只计已判定 184 条）
  …
② 最薄弱条款：CS-R12（达成率 0%，分母 529 条）
③ 连续不达标科室（≥2 期）：1 条 —— WARD01 · CS-R01：连续 2 期（2026-01、2026-03）
④ 条款空白清单（零覆盖 4 条）：CS-R05、CS-R06、CS-R08、CS-R10
分母口径说明：分母只计已判定（达标+不达标），待人工与本期豁免单列
```

## 5. `doctor` 环境体检

```
=== ① 绑定自检结论 ===
结论：通过｜错误 0｜警告 0｜提示 0
孤儿算子：无
=== ② 条款目录摘要 ===
条款数：14
算子分布（契约声明顺序）：
  daily_frequency：2 条（已实现）
  weekly_level_frequency：2 条（已实现）
  deadline：4 条（已实现）
  …
已实现算子：daily_frequency、weekly_level_frequency、deadline、participant_count、element_completeness、existence_check、semantic
待实现算子：无
=== ③ 凭据位配置（只报是否存在，绝不打印值） ===
  EMR_API_TOKEN：未配置
  HIS_DB_DSN：未配置
  HIS_DB_PASSWORD：未配置
  QC_API_TOKEN：未配置
  MODEL_BASE_URL：未配置
```

## 6. `replay` 待写回队列重放 / `recheck` 历史批次重跑

```
=== 待写回队列重放（M-G） ===
无待写回批次（队列空）。
```

```
=== 历史批次重跑比对（M-A 口径版本化） ===
批次：03ee828c497b…｜旧版本：v1-425f19f3-cal-2026-f18e1cff-lvl-v1｜新版本：v1-425f19f3-cal-2026-f18e1cff-lvl-v1
判定行：旧 28 → 新 28｜结论变化 0 条｜仅旧有 0｜仅新有 0
口径版本未变化：重跑结论与历史批次同口径可比。
```

## 7. 判定质量证据（金标准对拍与 benchmark）

* `reports/gold-matrix.md` / `.csv` —— 确定性子集（CS-R01–R13，83 例人工标注）混淆矩阵：**precision 1.0000 / recall 1.0000 / 拒判率（门槛口径）0.0000**，误判 0 条；拒判率双口径同源披露（原始待人工率 24.1% 为夹具负样本设计的正确拒判）。
* `reports/semantic-replay.md` —— 语义子集（CS-R14，小样本）替身回放，标注「仅验证通道正确性，不与确定性子集门槛混算」。
* `reports/benchmark.md` —— 人工基线 vs 本产品（40 例跨 2 病区）：确定性子集结论 **37/37 全一致**；差异 2 条均为语义通道未注入时的诚实降级；本产品端到端 0.497 s，增量缓存二跑比值 0.0091（< 1/5）。
* `reports/stress-report.md` + `reports/perf-baseline.json` —— 230 例合成压力集鲁棒性批跑（不崩 / 逐行可定位 / 结论不静默漂移）与性能基线。

## 8. 界面截图（真实窗口渲染）

`docs/screenshots/` 十张：CLI 实跑输出两张（`cli-check-batch.png` / `cli-verdict-ledger.png`）+ 窗口四态 × 两档视口八张（`main-full-*` / `empty-*` / `loading-*` / `error-*`，1440×900 与 1024×720）。采集脚本 `scripts/capture_docs_screenshots.py`，运行日志留轮次根 `logs/task14-screenshots.log`。