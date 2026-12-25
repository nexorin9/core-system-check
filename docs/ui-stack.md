# UI 技术选型（六项决策 · 核心制度执行核查系统）

> **生成方式（诚实注明）**：本文件骨架由 `python ..\cf_ui_ref.py --brief "医院质控核心制度核查桌面工作台" --stack pyqt --out .`
> 生成——该命令落盘的是**待填模板**（选型包明细另见 `docs/ui-brief.md`），不符合「直接产出选型决策文档」的预期，
> 故以下内容按**实际落地实现**手写填实，对齐 `plan.md` §1–2 与 `spec.md` §11。
> 硬约束见 `uis/UI_BASELINE.md`；机检 `python ..\cf_ui_ref.py --audit .` 要求 0 error。

## 场景

- 用户与岗位：医院质控员 / 科室QC员（日频：投递目录监听 + 跑批 + 逐条确认）；科主任（确认闸：逐条确认后才允许写回）。
- 使用设备与屏幕：院内 Windows 桌面终端（信息科统一下发），主视口 1440×900，窄窗口 1024×720 不塌。
- 单屏信息量：逐条款判定表约 18 行 × 8 列（主角）+ 顶部三块数值 + 左侧 240px 批次队列 + 右侧证据面板 + 底部趋势区。
- 使用时长与频次：月检集中使用约 30 分钟逐条看完一个月结论；日常常驻托盘、事件驱动跑批 → 信息密度高于普通后台，不需要深色模式（院内打印与投屏以浅色为准）。

## 决策一：渲染栈

- 选定：**PySide6 6.11.2**（桌面窗口 + 系统托盘常驻，不对外开监听端口）。
- 备选与否决理由：本地 Web 工作台（FastAPI + 静态前端）被否——交付形态由编排层锁定为桌面常驻小工具，且院内等保下不必要开端口；Electron/Tauri 被否——体积与内网部署成本不匹配单机场景。
- 与院内环境的约束：Qt 只在必须与本地文件系统深度交互时才选（投递目录监听、拖入 xlsx、SQLite 状态库、导出 xlsx——`uis/UI_BASELINE.md` 第八节）；**承诺 `theme.qss`**（生成物，覆盖 15 类控件，杜绝 Qt 默认样式「像半成品」）。

## 决策二：组件与样式方案

- 选定：**原生 Qt 控件 + 自建令牌层**（不引组件库）。
- 为什么不引重型 UI 框架：它们的默认皮肤恰恰是模板感的来源；GPL-3.0 的 `pyqt-fluent-widgets` 只看不搬（`uis/INDEX.md` 禁区纪律）。
- 令牌文件路径（写死）：真源 `design-system/default/tokens.json` → 派生 `src/core_system_check/ui/theme.qss`（Qt 侧生成物，`python -m core_system_check.ui.theme --check` 校验同步）与 `design-system/default/tokens.css`（文档/Web 侧导出）。界面代码除 `0`/`1px`/`100%` 外无裸色值、裸字号、裸间距——取值一律经 `ui/layout.py` 令牌访问器。

## 决策三：图标与字体

- 图标库：**Lucide 几何线性 SVG**（21 个，`assets/icons/{12,16}/`，`scripts/gen_icons.py` 生成，MIT）；打包方式=随包静态文件，装载时 `theme.icon_svg_bytes` 把 `currentColor` 占位替换成令牌色值。**emoji 禁作图标**（`cf_ui_ref --audit` error 级扫描）。
- 字体栈（中文系统栈落地）：`font.sans` = PingFang SC → HarmonyOS Sans SC → Source Han Sans SC → Microsoft YaHei → sans-serif；`font.mono` = ui-monospace → SFMono-Regular → Menlo → Consolas → monospace（条款号 / 行号 / 证据行 / 数值列）。
- 数字对齐策略：达成率、次数、时限分钟数、待人工条数、证据行号一律**等宽 + 右对齐 + tabular-nums**。QSS 无 `font-variant-numeric` 属性，等价做法两条都做：数值列统一等宽字体族；`theme.apply_tabular_nums` 打开 OpenType `tnum` 特性。

## 决策四：动效

- 时长令牌（四档）：`duration.1`=120ms / `duration.2`=180ms / `duration.3`=240ms / `duration.4`=320ms。
- 用在哪三处（不超过三处）：① 按钮按下 1px 位移 120ms（QSS `:pressed` 态承载）；② 面板切换（批次队列 ↔ 判定表详情）180ms；③ 判定表 ↔ 趋势视图切换 320ms（②③ 为预留档，随抽屉/趋势任务启用）。禁止：无限循环装饰动效、用动效掩盖慢加载、动 width/height/top/left。
- reduced-motion 降级方式：QSS 无 `prefers-reduced-motion` 媒体查询，等价物为**显式开关**——菜单「设置 → 减弱动效」→ `theme.set_reduce_motion(True)` → `theme.motion_scale(tokens, reduce_motion=True)` 四档时长归零；**状态变化本身保留**（不靠动效表达「变了」）。测试断言：`tests/test_ui_wiring.py::test_reduce_motion_switch_zeroes_durations`。

## 决策五：数据可视化

- 图表库：**不引第三方图表库**（plan.md §2「简化」：引图表库会让皮肤成为模板感来源）；条款达成率趋势用 **QPainter 自绘细折线**（坐标轴 + 刻度 + 数据点；一张图只表达一个结论，标题结论式文案如「CS-R01 达成率近 N 期走势」；空态/单批/多批三态文案齐备）。
- 表格实现：`QTableView` + `QAbstractTableModel`（消费 `reporting/ledger.py` 的 `VerdictLedger.qt_value`，**不用 QTableWidget 逐格塞**）；粘性表头（QTableView 表头不随内容滚动）；**>200 行分页、每页 100**（不虚拟滚动——质控员要逐条翻，分页比虚拟滚动更顺手）；行高 32px、表头 40px；导出=《核查底稿》csv/xlsx（`reporting/export.py`，含分母口径说明与降级标注字段）。
- 空态与错态文案：具体到下一步动作（docs/DESIGN.md §4 七态矩阵）——空态「本月还没有投递记录——把病区导出的 xlsx 拖进来，或放进投递目录 inbox/{病区}/{期间}/，或点『从 EMR 取数』；也可点『载入示例批次』」；错态「取数失败：{错误码}——{原因}——已保留上次结果，点『重试』」；加载态=骨架行 + 顶部进度条（>400ms 即时反馈、>2s 进度条、>10s 分步日志）。

## 决策六：视觉验收方式

- 截图工具与视口：离屏渲染（`QT_QPA_PLATFORM=offscreen` + `window.grab()`）。主视口 **1440×900**（满数据、加载态）与 **1024×720**（窄窗口不塌）两档；Web 视口 768/390 本轮不适用（桌面应用无 Web 面）。
- 必备状态截图：`tests/capture_ui_skeleton.py` → `out/ui-skeleton.png`（满数据骨架）；`scripts/capture_screenshots.py` → `out/ui-loading.png` / `out/ui-empty.png` / `out/ui-error.png`（三态）；`docs/screenshots/` 的 CLI 底稿截图与四视口补齐属收尾任务（任务 14）。
- 评审依据：`uis/oil-ui/references/visual-review.md` 截图评审协议 + `uis/UI_BASELINE.md` §9 验收清单；机检 `python ..\cf_ui_ref.py --audit .`（0 error）；源码扫描断言入测试（`tests/test_ui_skeleton.py` + `tests/test_ui_wiring.py`：无 emoji / 无裸色值 / 无裸几何字面量 / 焦点态覆盖 / tab 序遍历）。

## 依据

- 参考仓库与条目（逐条 `uis/...` 路径）：
  - `uis/ant-design/`——中后台表格行高纪律与 8px 栅格（判定表密度参照）；
  - `uis/vue-vben-admin/`——左侧栏 240px 布局骨架（批次队列宽度同源）；
  - `uis/qdarkstyle/`——QSS 变量化写法（令牌注入 QSS 模板的做法参照）；
  - `uis/oil-ui/`——「一屏一个主角」与主动作纪律（全屏唯一 primary 按钮）；
  - `uis/modern-web-guidance/`——空态/错态/加载态组件写法与 WCAG 2.4.7 焦点可见；
  - `uis/UI_BASELINE.md`——硬约束真源（令牌先行 / 七态齐备 / 语义四色 / 验收清单）。
- 与 `uis/UI_BASELINE.md` 的偏离项及理由（docs/DESIGN.md §8 已记）：
  1. QSS 不支持 `box-shadow`——层级改用 hairline 描边 + 背景色差表达（`shadow.*` 令牌保留给导出报告与文档侧）；
  2. QSS 不支持 `rem`——字号用 px（Qt 逻辑像素，高 DPI 自适应；`--audit` 的 PX_FONT_SIZE warn 为既定偏离）；
  3. 表格数值列 `tabular-nums` 用等宽字体 + OpenType `tnum` 实现（等价于 CSS `tabular-nums`）；
  4. `prefers-reduced-motion` 用显式菜单开关等价实现（QSS 无该媒体查询）。
- 视觉北极星（spec §11）：像医院质控月报既有的「条款号 + 达成率 + 缺项」表格密度（参照 Stripe Dashboard 的信息密度、Linear 的克制），再加本产品自己那一下——**每一行判定直接挂着可点开的原文片段与依据条文**，点开就是出事那天的那份记录。