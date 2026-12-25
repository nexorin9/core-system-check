# 核心制度执行核查系统

> 把本月病区查房 / 会诊 / 术前讨论的执行记录连同排班表投进窗口，系统按《医疗质量安全核心制度要点》18 项逐条款判定，当场给出「哪条制度、哪天、哪条记录不达标」的**条款号 + 依据条文 + 原文证据行**；科主任逐条确认后一次幂等写回质控台账生成整改任务单。

面向**临床科室质控员**（每月末批次、每周抽查）、**科主任**（逐条确认）、**质控科院级质控数据岗**（季度条款级汇总）与**整改责任科室**（整改回流）的桌面常驻工具。判定依据取自《医疗质量安全核心制度要点》（**国卫医发〔2018〕8号**）原文条款，条款目录数据化，口径变更即升版本，历史批次可重跑比对。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 临床科室质控员 | 每月末做本科室核心制度自查批次；每周抽查若干条款 | 逐条款判定表：条款号 + 结论 + 依据条文 + 出事那天的原文那一行 + 该条款达成率 |
| 科主任 | 每周复核一次「待科室确认」的判定 | 待确认清单（逐条给出建议结论与依据条文），确认后才允许写回；模型结论永不自动确认 |
| 质控科院级质控数据岗 | 每季度做一次全院汇总 | 条款级达成率排行、最薄弱条款、连续不达标科室、条款空白清单 |
| 整改责任科室 | 整改任务单回流后 | 整改回流状态（待整改 / 整改中 / 已闭环）与闭环计数 |
| 信息科 | 科室交上来的导出文件读不进去时 | 逐行错误清单：第几行、哪个错误码、怎么改，不用靠猜 |

> 本表只写岗位口语与业务时刻。接口路径、协议、字段名统一见「命令 / API / 配置说明」与 [docs/cli.md](docs/cli.md)。

## 能力要点

- **判定到条款，不是笼统的「合规 / 不合规」**：每条结论都带条款号与依据条文原文，科主任追问「凭什么判我科室不达标」时当场答得上来。
- **给出证据行，不给结论了事**：不达标的结论直接挂出「出事那天的原文那一行 + 行号」，点开就能回到原始记录核对。
- **坏行不丢、错因分得开**：多表头、合并单元格残留、GB18030 生僻字、缺列脏行逐行报错并定位到行号，计数进批次摘要「解析失败 N 行」，绝不静默丢行。
- **口径缺失不猜**：没有排班记录就没有工作日口径，相关判定标「待人工」而不是按周一到周五当成工作日；缺日历版本 / 级别口径 / 分钟精度时相关条款整体判不可判定。
- **达成率分母干净**：不可判定与本期豁免单列，不混进分母——「没查出来」不会被算成「查了不达标」。
- **人工确认闸不可绕过**：判定一律停在「待科室确认」，确认后才幂等写回；重复提交不产生第二份整改任务单。
- **判得对有证据**：89 例人工标注金标准对拍，确定性子集（CS-R01–R13）precision / recall / 拒判率三数达门槛才算判定内核可进批量运行（见 [reports/gold-matrix.md](reports/gold-matrix.md)）。

## 快速开始

### 依赖

- Python ≥ 3.10（开发与验证环境为 3.10）
- 桌面界面需要 PySide6 6.11.2；院内 Win7 / Win8 终端可降到 PySide6 6.5 LTS，改动只在 QSS 令牌层
- 运行期依赖：`openpyxl`（xlsx 读写）、`charset-normalizer`（编码嗅探）、`httpx`（出站 HTTP）、`PyYAML`（条款目录）

### 安装

```bash
# 1. 建虚拟环境
python3 -m venv .venv && source .venv/bin/activate

# 2. 装依赖
pip install -r requirements.txt

# 3.（可选）装本包，让 python -m core_system_check.cli 直接可用
pip install -e .
```

未安装本包时，把 `src` 挂进路径即可（PowerShell：`$env:PYTHONPATH = "src"`）。

### 配置

凭据位全部从**环境变量**读，仓库里只有 `.env.example`（只写键名与用途，不含任何真实值）。全量配置项表见 [docs/cli.md](docs/cli.md)。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `EMR_BASE_URL` | `https://emr.internal.example-hospital.cn` | EMR 正式接口基址（读病区执行记录） |
| `EMR_API_TOKEN` | 空 | EMR 读接口 Bearer 令牌；未配置取数报「凭据位未配」 |
| `HIS_DB_DSN` / `HIS_DB_PASSWORD` | 空 | HIS Oracle 只读视图连接串与口令（只读账号 `his_ro_user`），不回显到错误信息 |
| `QC_BASE_URL` | `https://qc.internal.example-hospital.cn` | 质控台账基址（写回整改任务单 / 季度汇总） |
| `QC_API_TOKEN` | 空 | 质控台账写回 Bearer 令牌；未配置写回报 `E_WRITEBACK_NOT_CONFIGURED` 零请求 |
| `MODEL_BASE_URL` / `MODEL_API_KEY` / `MODEL_NAME` | 空 | 语义判定通道（OpenAI-compatible）；未配置时 CS-R14 整体降级「待人工判定」 |
| `MODEL_TIMEOUT_SECONDS` / `MODEL_CONNECT_TIMEOUT_SECONDS` / `MODEL_MAX_RETRIES` | `30` / `5` / `2` | 读超时 / 连接超时 / 重试上限（规格硬上限 2） |

### 构建与验证

```bash
# 跑测试（全量 718 例）
python -m pytest -q

# 跑一条真实形态样例的核查，产物落在 out/
python -m core_system_check.cli check --sample tests/samples/ward_round_export.csv --rule-set v1

# 看产物
head -3 out/verdicts.csv && cat out/parse_errors.csv
```

### 主命令速查

```bash
# 桌面入口（主窗口 + 托盘常驻；首启自动载入示例批次，打开即见满数据）
python -m core_system_check.ui

# 跑一个批次：取数 → 判定 → 落《本批核查底稿》与错误清单
python -m core_system_check.cli check --sample <导出文件> [--roster <排班表>] [--out-dir out]

# 导出底稿 xlsx/csv（--sample 跑判定并登记状态库；--batch-ref 从库直读）
python -m core_system_check.cli export --sample <导出文件> [--db out/check_state.db]

# 条款级统计（排行 / 最薄弱 / 连续不达标 / 空白清单）
python -m core_system_check.cli stats [--period 2026-03] [--rule-set v1]

# 环境体检（绑定自检 + 目录摘要 + 凭据位存在性）
python -m core_system_check.cli doctor

# 重放待写回队列 / 按新版本重跑历史批次并比对结论
python -m core_system_check.cli replay --db out/check_state.db
python -m core_system_check.cli recheck --batch-ref <批次号> --sample <原始导出文件>
```

全量参数见 [docs/cli.md](docs/cli.md)。

## 命令 / API / 配置说明

### 关键配置项

判定口径（阈值、依据、能否自动整改）不在环境变量里，而在**条款目录** `src/core_system_check/clauses/catalog.yaml`：改口径改数据，不改代码；口径变化自动抬升 `rule_set_version`，受影响历史批次进「口径已变更，需重跑」告警。

### CLI 子命令 / 接口端点

| 命令或路径 | 用途 | 关键参数 |
|------------|------|----------|
| `cli check` | 跑一个批次并导出核查底稿 | `--sample`（必填）`--roster` `--rule-set` `--catalog` `--out-dir` |
| `cli export` | 导出《本批核查底稿》xlsx / csv，判定行登记状态库 | `--sample` 或 `--batch-ref`（二选一）`--db` `--out-dir` |
| `cli stats` | 条款级统计：排行 / 最薄弱 / 连续不达标 / 空白清单 | `--db` `--rule-set` `--period` `--catalog` |
| `cli doctor` | 体检：绑定自检 + 目录摘要 + 凭据位存在性（不打印值） | `--rule-set` `--catalog` |
| `cli replay` | 重放待写回队列（成功清标记；确认失效拒发保留） | `--db` |
| `cli recheck` | 按新规则集版本重跑历史批次并比对结论 + 口径告警 | `--batch-ref` `--sample`（必填）`--show` |
| `GET {emr_base_url}/api/v1/ward-records` | 读病区执行记录 | `ward_code` `period` `types`；`Authorization: Bearer $EMR_API_TOKEN` |
| `HIS_PKG_DUTY_ROSTER(:ward_code,:period)` | 读排班（查房级别 / 是否工作日） | Oracle 只读账号 `his_ro_user`；口令 `$HIS_DB_PASSWORD` |
| `HIS_PKG_OPERATION(:from,:to)` | 读手术事件（术者 / 起止时刻） | 同上 |
| `POST {qc_base_url}/api/v1/core-system-check-batches` | 幂等写回已确认判定，生成整改任务单 | 头 `Idempotency-Key: sha256(病区\|期间\|规则集版本)`；body 九字段见 spec §2④ |
| `POST {qc_base_url}/api/v1/core-system-rollups` | 季度条款级汇总写回 | 幂等键 `sha256(期间\|规则集版本)`；口径不可比即拒发 |

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| 文件既不是 UTF-8 也不是 GB18030 | `E_ENCODING`，整批不可用 | 让信息科另存为 UTF-8 或 GB18030 后重新投递 |
| 某行字段数少于表头列数 | 该行 `E_PARSE_MISSING_COLUMN`，**不参与判定但不丢弃**，计入「解析失败 N 行」 | 按行号核对原始导出，确认该行是否被截断 |
| 必填字段为空（如记录编号） | 该行 `E_PARSE_EMPTY_FIELD` | 补齐该字段；空值不做默认值兜底 |
| 该日该医师无排班记录 | 相关判定 `E_ROSTER_MISSING` → **待人工**，不按周一到周五当工作日 | 补排班表，或将该日整体标为待人工 |
| 正文含计划性表述（「拟明日查房」） | 该组 `E_SEMANTIC_PENDING` → **待人工**，不计入次数 | 由语义通道或质控员人工判定后再确认 |
| EMR 接口 401 / 403 / 404 / 5xx / 超时 / 缺字段 | 六类独立错误码（`E_HTTP_401` 等），**保留上次结果**并标「沿用上次结果」 | 凭据位未配与只读账号无权限是两回事，按错误码处置后重试 |
| HIS 视图连不上 / 无 EXECUTE 权限 / 字段改名 | `E_DB_UNREACHABLE` / `E_DB_NO_PERMISSION` / `E_DB_FIELD_MISSING` 三类分开 | 口令与 DSN 不回显；联系信息科核对只读账号与视图名 |
| 导出缺「级别」列 / 时间只到小时 | 能力探测降级：CS-R03/R04 / CS-R09 整体「不可判定」，其他条款照常，批次标「部分失败」 | 补列或换全精度模板重导；缺列绝不填默认值 |
| 语义判定通道不可达 | CS-R14 全部标「待人工」，批次打「降级批」标记，**不推进状态、不触发写回**；确定性条款照常并标「部分降级」 | 恢复模型服务后重跑补齐语义结论 |
| 写回 409 / 422 / 5xx / 超时 | 409=已存在取首次结果；422=不附不重试进错误清单；5xx/超时退避 ≤2 次，超次置 `pending_writeback` | 结论保留在本地 SQLite 不丢；`cli replay` 重放失败队列 |
| 季度汇总口径不可比 | 参与批次 `rule_set_version` 不一致 → 整批拒发，不产出排行 | 先 `cli recheck` 重跑历史批次对齐口径，再发汇总 |

完整错误码表（每码带中文处置提示）见 `src/core_system_check/errors.py` 与各模块 `errors.py`。

### 对接现有系统

- **读**：EMR 正式接口（HTTP GET + `Bearer $EMR_API_TOKEN`）、HIS Oracle 只读视图（`$HIS_DB_DSN` / `$HIS_DB_PASSWORD`）、文件投递目录 `inbox/{ward_code}/{period}/`（xlsx / csv / GB18030）。三路落进同一套内部结构，conformance 测试逐字段可对拍。
- **写**：质控台账 `POST {qc_base_url}/api/v1/core-system-check-batches`，凭据位 `$QC_API_TOKEN`，带 `Idempotency-Key`。失败语义分清：`409` = 已存在（取首次结果）、`422` = 字段不合规（不重试，进错误清单）、`5xx` 与超时 → 指数退避 ≤2 次，超次置待写回标记位，**结论绝不丢**。
- **验证方式**：院内真实接口需要院内凭据；本仓库用**脱敏样例**跑通全链，出站客户端与字段规范按上表实现，凭据一律从环境变量读，不硬编码、不入仓库。本环境无真实 EMR / HIS / 台账实例，出站协议形态以协议替身在测试数据层验证（替身不是最终集成面）。

## 典型场景

### 场景 1：科室质控员 · 月末跑一次全量批次

1. 从病区系统导出本月执行记录与排班表，丢进投递目录 `inbox/WARD01/2026-03/`。
2. 窗口监听到达即入队跑批，按 14 条可判定条款逐条判定，给出条款号、依据条文与证据行；无法判定的条目单列「待人工」。
3. 导出《本批核查底稿》交科主任复核。

```bash
# 运维等价命令
python -m core_system_check.cli check --sample inbox/WARD01/2026-03/ward_round_export.csv --roster inbox/WARD01/2026-03/ward_duty_roster.csv --out-dir out/2026-03
```

### 场景 2：科主任 · 逐条确认后写回整改任务单

1. 在窗口里点开某条不达标判定，右侧证据面板显示出事那天的原文那一行与行号。
2. 逐条确认 / 撤回 / 批量确认未达标条款；确认动作锁定当时的判定内容快照（快照失效须重确认）。
3. 一次性幂等写回质控台账，生成整改任务单；重复提交不产生第二份（409 取首次结果）。

### 场景 3：质控科 · 季度条款级汇总

1. 选定季度与规则集版本，`cli stats` 比对参与批次的口径版本。
2. 版本不一致则整批标「口径不可比」并拒发——口径变了，排名不可比；先 `cli recheck` 重跑对齐。
3. 口径一致才产出条款级排行、最薄弱条款、连续不达标科室与条款空白清单（制度写在纸上却没人查的条款）。

### 场景 4：信息科 · 排查「导出读不进去」

1. 跑一次 `cli doctor` 看绑定自检与凭据位，再 `check` 看错误清单：第几行、哪个错误码、怎么改。
2. 按行号回到原始导出核对：缺列的行是导出被截断，空值是模板缺字段，时间非法是源系统格式不一致。
3. 改完重投，批次摘要里的「解析失败 N 行」归零即整批可用。

### 场景 5：质控员 · 本期不适用的条款走豁免

1. 对某条款本期不适用（如急诊手术未术前讨论属制度豁免），在批次里提交豁免申请并**必填理由**。
2. 理由为空或「其他」这类无信息量文本一律拒绝（`E_EXEMPT_NO_REASON`）。
3. 豁免条目单列「本期豁免」，不计入达成率分子，导出与审计中可见——豁免不是漏查的暗门。

### 场景 6：整改责任科室 · 整改回流闭环

1. 台账侧整改任务单状态回流，批次从「已提交」推进「整改中」。
2. 整改完成回流置「已闭环」，闭环计数落库并可回指任务单；重复回流幂等只计一次。
3. 全程审计留痕，飞检时可逐步回放状态怎么变的。

### 场景 7：临床科室 · 每周抽查

1. 周中把本周查房 / 会诊记录投进 `inbox/`，窗口到点或手动跑批。
2. 只看「不达标 + 待人工」两类行：不达标行点开证据行核对原文，待人工行按原因码补数据（排班 / 级别 / 分钟精度）。
3. 抽查结论同样过确认闸——系统不替任何人做定性。

## 输出样例

按产物分节的完整样例（真实运行输出）见 [docs/examples.md](docs/examples.md)：`check` 终端输出 / 《本批核查底稿》csv+xlsx / 解析错误清单 / `stats` 统计 / `doctor` 体检 / `replay` 与 `recheck` / 金标准对拍与 benchmark 证据 / 界面截图。

`check` 实测摘要（14 条款 / 28 判定行，语义通道未配置时 CS-R14 诚实降级）：

```
条款数：14｜判定行数：28｜规则集版本：v1-425f19f3-cal-2026-f18e1cff-lvl-v1
  CS-R01：达标 3／不达标 4／待人工 3｜达成率 43%（分母只计已判定 7 条）
  CS-R14：达标 0／不达标 0／待人工 13｜达成率 0%（分母只计已判定 0 条）
[降级] 语义通道未配置：CS-R14 全部待人工（降级批，不产出任何自动结论）
```

## 概念 / 实测对照

### 视觉目标

结构化视觉目标卡见 [`docs/concepts/视觉目标卡.md`](docs/concepts/视觉目标卡.md)：三态画面（起始态 / 首个可用瞬间 / 成形态）、配色、字体层级、表格密度与必须可达的约束。本环境不具备图像生成能力，因此只保留结构化视觉目标卡，不伪造概念图。

### 实测证据（真实窗口渲染，非设计稿）

主屏满数据（1440×900 与 1024×720 两档，布局不塌、数值列不错位）：

![主屏满数据 1440×900](docs/screenshots/main-full-1440x900.png)

![主屏满数据 1024×720](docs/screenshots/main-full-1024x720.png)

空态（下一步动作具体到投递目录 / 从 EMR 取数 / 载入示例批次）与加载态（骨架行 + 进度条）：

![空态](docs/screenshots/empty-1440x900.png)

![加载态](docs/screenshots/loading-1440x900.png)

错态（错误码 + 原因 + 保留上次结果 + 重试）：

![错态](docs/screenshots/error-1440x900.png)

CLI 实跑输出（任务 3 时点采集，仍为当前行为）：

![CLI 实跑输出：批次判定与逐行错误](docs/screenshots/cli-check-batch.png)

![《本批核查底稿》真实片段](docs/screenshots/cli-verdict-ledger.png)

> **诚实标注**：视觉目标卡描述的是完整产品形态（三栏成形态、趋势区多期数据），实测截图来自当前已落地的功能批次——本批示例只有单批次数据，趋势区呈现「至少两期才成趋势」提示而非完整折线；空 / 错 / 加载三态为真实状态切换渲染，非合成图。两者在视觉上必然有差距，不声称完全一致，也不生成事后效果图来抹平差距。

## 架构与数据流

```
 取数三形态                    判定内核（五节点流水线）              闭环（M-G）
┌────────────────────┐   ┌─────────────────────────────┐   ┌──────────────────────┐
│ EMR 正式接口（读）   │   │ 解析：编码嗅探·表头探测·坏行   │   │ 人工确认闸（科主任逐条）│
│ HIS 只读视图（读）   │──>│ 逐行报错不丢弃·能力探测缺列不猜 │──>│ 确认锁定快照·无确认拒写 │
│ 文件投递 inbox（读） │   ├─────────────────────────────┤   ├──────────────────────┤
│ 三路落同一内部结构    │   │ 实体绑定→规则（七算子族）      │   │ 幂等写回质控台账       │
│ conformance 可对拍   │   │ →语义（ModelGateway 只占R14） │   │ Idempotency-Key       │
└────────────────────┘   │ →汇总；口径缺失→待人工不猜      │   │ 409/422/5xx 退避≤2    │
                         ├─────────────────────────────┤   │ pending_writeback    │
 语义通道（M-E）          │ 判定行：条款号·依据·证据行·    │   │ 结论不丢·replay 重放   │
 不可达→降级批全待人工    │ 算子参数·判定路径·分母口径      │   ├──────────────────────┤
 不推进状态不触发写回      │ 达成率分母只计已判定           │   │ 整改回流→已闭环→季度汇总│
                         └─────────────────────────────┘   │ （口径不可比即拒发）    │
 存储与常驻（M-H/M-J）                                       └──────────────────────┘
 SQLite 状态库·增量缓存命中即跳过·月度归档
 桌面窗口+托盘·投递目录监听·定时批次·重启续跑
 工作日历：公开来源抓取+断网离线快照+版本登记
```

完整模块地图、审计链设计与部署边界见 [docs/architecture.md](docs/architecture.md)。

### 关键不变量

- **幂等键**：写回幂等键 `sha256(病区 | 期间 | 规则集版本)`；同一批次重放，台账侧仍只有一份，第二次返回首次结果。
- **并发 / 重放防护**：投递目录 500ms 防抖 + batch_ref 去重；写回失败退避 ≤2 次后置 `pending_writeback`，重放不产生第二份；确认快照失效须重确认。
- **状态校验**：批次 6 态显式转移表，非法跃迁报错（`E_STATE_TRANSITION_REJECTED`）；「部分失败 / 降级批 / 待写回」是与主状态并存的标记位；状态只由确认动作推进。
- **失败不静默改数据**：坏行、缺列、编码错一律进错误清单并计入「解析失败 N 行」；取数失败保留上次结果；解析失败只影响该行，不影响同批其他记录。
- **口径缺失不猜**：缺日历 / 级别口径 / 分钟精度时，相关条款判「不可判定」并计入待人工，不按默认值兜底。
- **达成率分母干净**：不可判定与本期豁免单列，不进分母、不计分子。

## 安全与合规边界

- 本系统判定的是**核心制度执行情况**（记录是否发生、次数是否达标、时限是否满足），**不输出诊断与治疗建议**。
- **不自动签名、不代签**：抢救主持人签名、术前讨论签字等只能核验「有没有」，不能替任何人签。
- **模型结论不自动生效**：语义判定结果一律停在「待科室确认」，模型不可达时语义条款整体降级为「待人工判定」，不产出自动结论、不推进状态、不触发写回。
- **「判不了」的不判**：缺陷严重程度分级、是否构成违规、是否需上报卫健（CS-R17/R18/R19）均显式留白由质控员人工填写，系统不代为定性。
- **凭据安全**：一律环境变量读取，不硬编码、不入仓库、不回显到错误信息；导出物按院内脱敏规则处理住院号。

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 端到端竖切跑通 | `python -m core_system_check.cli check --sample tests/samples/ward_round_export.csv --rule-set v1` | 退出码 0，`out/verdicts.csv` 含 28 条判定行（14 条款；CS-R01 达标 3 / 不达标 4 / 待人工 3，CS-R14 降级待人工 13） |
| 坏行逐行报错不丢弃 | `cat out/parse_errors.csv` | 3 条错误，行号 15 / 16 / 17 与源文件一致，错误码各不相同 |
| 依据可回指 | `grep '国卫医发' out/verdicts.csv` | 每条判定行都带依据文号与依据条款 |
| 金标准对拍达门槛 | `python -m pytest tests/test_gold_matrix.py -q` | 通过；确定性子集 precision ≥ 0.90 / recall ≥ 0.85 / 拒判率 ≤ 15%（实测三数见 reports/gold-matrix.md） |
| 重复运行结论一致 | 同上 check 命令连跑两次后比对 `out/verdicts.csv` | 两次产物逐字节一致 |
| 增量缓存二跑提速 | `python scripts/benchmark.py` | 二跑耗时 < 首跑 1/5（实测比值 0.0091），结论逐条一致 |
| 测试全绿 | `python -m pytest -q` | 718 passed / 0 failed |
| 界面审计 | `python ../cf_ui_ref.py --audit .` | 0 error（两条 warn 为既定偏离，见 docs/DESIGN.md） |

## 项目结构

```
core-system-check/
├── README.md / requirements.txt / pyproject.toml / conftest.py / .env.example / qrcode.jpg
├── design-system/default/            # 设计令牌唯一真源（tokens.json / tokens.css / MASTER.md）
├── assets/icons/{12,16}/             # 线性 SVG 图标（21 个 × 2 档，禁 emoji）
├── docs/
│   ├── concepts/视觉目标卡.md         # 视觉目标（结构化卡片，不伪造概念图）
│   ├── screenshots/                  # 真实运行截图（CLI 2 张 + 窗口四态 × 两档视口 8 张）
│   ├── DESIGN.md / ui-stack.md       # 视觉规范 / UI 选型六项决策
│   └── cli.md / examples.md / architecture.md   # CLI 全量参数 / 输出样例 / 架构与审计链
├── scripts/                          # make_samples / gen_synthetic / gen_stress / gen_icons /
│                                     # capture_cli_output / capture_screenshots /
│                                     # capture_docs_screenshots / benchmark
├── src/core_system_check/
│   ├── __main__.py / cli.py / config.py / errors.py   # 入口 / 运维通道 / 凭据位 / 错误码表
│   ├── adapters/    # 取数三形态：emr_api / his_db / file_drop / binding / capability / conformance / cache
│   ├── clauses/     # 条款目录：catalog.yaml / binding / version / selectors / overrides / basis 依据正文
│   ├── engine/      # 判定内核：operators / calendar / merge / verdicts / pipeline / reasons / gold_bridge / statistics
│   ├── gold/        # 金标准：schema / matrix / attribution / revision
│   ├── semantics/   # 语义通道：gateway / schema / judge / errors / degrade / audit / replay
│   ├── workflow/    # 闭环：states / confirm / writeback / audit / closure / rollup / errors
│   ├── store/       # 存储：db / repo / cache（SQLite + 六仓储 + 增量缓存 + 月度归档）
│   ├── calendars/   # 数据基座：fetch / model / snapshot / work_calendar + snapshot/*.yaml
│   ├── reporting/   # 证据产出：ledger / drafts / export
│   └── ui/          # 界面：theme / main_window / workbench / batch_queue / verdict_table /
│                    #        evidence / trend / watcher / layout
├── reports/         # 判定质量证据：gold-matrix / semantic-replay / benchmark / stress-report / perf-baseline
└── tests/
    ├── samples/ gold/ stress/ scale/   # 真实形态样例 / 人工标注 89 例 / 压力 230 例 / 规模底座（四目录物理分开）
    └── test_*.py              # 全量测试（竖切 / 金标准 / 令牌 / 适配 / 算子 / 对拍 / 语义 / 闭环 / 存储 / 界面 / 集成接线）
```

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)