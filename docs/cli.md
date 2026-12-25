# CLI 全量参数与桌面入口

> 运维排障通道。日常场景走桌面窗口（`python -m core_system_check.ui`）；本文件是 CLI 全量参数参考，README 只保留速查。

所有命令在产品目录（`core-system-check/`）下运行。未安装包时先挂路径：

```bash
# PowerShell
$env:PYTHONPATH = "src"
# bash / Git Bash
export PYTHONPATH=src
```

或 `pip install -e .` 后直接 `python -m core_system_check.cli …`。

## 子命令总览

| 子命令 | 用途 | 退出码 |
|---|---|---|
| `check` | 跑一个批次：取数 → 五节点判定流水线 → 落《本批核查底稿》与错误清单 | 0 成功；2 取数/目录致命错误 |
| `export` | 导出《本批核查底稿》xlsx + csv；`--sample` 模式同步登记状态库供 `stats` 消费 | 0 / 2 |
| `stats` | 从状态库读判定行跑四类条款级统计（排行 / 最薄弱 / 连续不达标 / 空白清单） | 0 |
| `doctor` | 绑定完整性自检 + 条款目录摘要 + 凭据位配置（只报存在，绝不打印值） | 0 通过；2 自检错误 |
| `replay` | 重放待写回队列（`pending_writeback` 批次重新写回，成功清标记） | 0 |
| `recheck` | 按（新）规则集版本重跑历史批次并比对结论 + 口径变更告警 | 0 / 2 |

## check

```bash
python -m core_system_check.cli check --sample <导出文件> [选项]
```

| 参数 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `--sample` | 是 | — | 病区执行记录导出文件（csv / xlsx；多表头 / GB18030 / 脏行均可读，坏行逐行报错不丢弃） |
| `--roster` | 否 | 样例同目录 `ward_duty_roster.csv` | 排班表路径；缺失时相关判定标「待人工」（不按周一到周五当工作日） |
| `--rule-set` | 否 | `v1` | 规则集版本 |
| `--catalog` | 否 | 内置 `clauses/catalog.yaml` | 条款目录路径 |
| `--out-dir` | 否 | `out/` | 产物目录（`verdicts.csv` + `parse_errors.csv`） |

输出含：来源文件与编码、读取行数 / 可用记录 / 解析失败行数、条款数 / 判定行数 / 规则集版本、工作日历口径登记状态、逐条款达成率（分母只计已判定）、降级说明（语义通道未配置时 CS-R14 全待人工）、口径冲突清单、拒判行数、底稿与错误清单路径、坏行逐行明细。

## export

```bash
python -m core_system_check.cli export (--sample <导出文件> | --batch-ref <批次号>) [选项]
```

| 参数 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `--sample` | 二选一 | — | 跑判定后导出；判定行同步登记进状态库（**不推进批次状态**——状态只由确认动作推进） |
| `--batch-ref` | 二选一 | — | 不跑判定，直接从状态库读该批次判定行导出（含确认人 / 确认时间列） |
| `--roster` / `--rule-set` / `--catalog` | 否 | 同 check | 同 check |
| `--out-dir` | 否 | `out/` | 产物目录（`核查底稿.csv` + `核查底稿.xlsx`） |
| `--db` | 否 | `out/check_state.db` | 状态库路径 |

豁免行独立分区（xlsx 单独 sheet「本期豁免」；csv 分区注释行），不计入达成率分子；导出为脱敏后数据（住院号掩码「脱敏样例-末4位」）。

## stats

```bash
python -m core_system_check.cli stats [选项]
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--db` | `out/check_state.db` | 状态库路径 |
| `--rule-set` | 全部 | 只统计该规则集版本的批次 |
| `--period` | 全部 | 只统计该期间（`YYYY-MM`）的批次 |
| `--catalog` | 内置 | 条款目录路径（空白清单用） |

参与批次 `rule_set_version` 不一致 → 整批标「口径不可比」并拒绝产出比较类结果（排行 / 最薄弱 / 连续不达标为空）；条款空白清单属覆盖审计，不受版本可比影响。

## doctor

```bash
python -m core_system_check.cli doctor [选项]
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--rule-set` | `v1` | 规则集版本 |
| `--catalog` | 内置 | 条款目录路径 |

三段输出：① 绑定自检结论（错误 / 警告 / 孤儿算子，坏目录退出码 2）② 条款目录摘要（条款数 / 算子分布 / 已实现与待实现）③ 凭据位配置（`EMR_API_TOKEN` / `HIS_DB_DSN` / `HIS_DB_PASSWORD` / `QC_API_TOKEN` / `MODEL_BASE_URL` 只报是否配置，绝不打印值）。

## replay

```bash
python -m core_system_check.cli replay [选项]
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--db` | `out/check_state.db` | 状态库路径 |

对 `pending_writeback` 批次重新走写回：成功清标记；重放时确认已被撤回 / 快照已失效的批次拒发且保留标记（落审计）；单个批次失败不炸整个队列。质控台账凭据位未配置时如实报 `E_WRITEBACK_NOT_CONFIGURED`，不发任何请求。

## recheck

```bash
python -m core_system_check.cli recheck --batch-ref <批次号> --sample <原始导出文件> [选项]
```

| 参数 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `--batch-ref` | 是 | — | 状态库批次引用 |
| `--sample` | 是 | — | 原始数据源文件（与首跑同一份） |
| `--roster` / `--rule-set` / `--catalog` / `--db` | 否 | 同 check | 同 check |
| `--show` | 否 | `10` | 结论变化清单最多打印行数 |

输出旧 / 新规则集版本、判定行数与结论变化比对；版本变化时附「口径已变更，需重跑」告警（幂等键随版本变化，台账侧视作新批次）。

## 桌面入口

```bash
python -m core_system_check.ui
```

主窗口 + 系统托盘常驻：首启自动载入示例批次（打开即见满数据工作台）；投递目录监听（`inbox/{病区}/{期间}/` 新文件到达即入队跑批，500ms 防抖 + 去重，进程重启后未完成批次自动续跑）；定时批次；确认闸交互（逐条 / 批量确认与撤回，写回前置确认校验）；写回进度与待写回清单；降级批徽标。托盘在 offscreen / 无托盘环境下降级为主窗口运行（控制器逻辑不受影响）。

## 出站接口（写侧）

| 面 | 协议 / 凭据位 | 幂等 / 失败语义 |
|---|---|---|
| 质控台账写回 | `POST {qc_base_url}/api/v1/core-system-check-batches` + `Bearer $QC_API_TOKEN` | `Idempotency-Key: sha256(病区\|期间\|规则集版本)`；409=已存在取首次结果；422=不附不重试进错误清单；5xx/超时退避 ≤2 次，超次 `pending_writeback`，结论不丢 |
| 季度汇总写回 | `POST {qc_base_url}/api/v1/core-system-rollups` | 幂等键 `sha256(期间\|规则集版本)`；批次 `rule_set_version` 不一致 → 整批「口径不可比」拒发 |

body 字段规范见 `spec.md` §2④⑤（轮次根）与 `workflow/writeback.py` / `workflow/rollup.py` 模块文档。本环境无院内台账实例，出站形态以协议替身在测试数据层验证；生产对接配置环境变量即可。