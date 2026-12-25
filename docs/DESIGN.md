# 设计规范：核心制度执行核查系统

> 面向开发者与界面验收：界面长什么样、为什么这么长、怎么改。
> 硬约束是 `uis/UI_BASELINE.md`（令牌先行 / 一屏一个主角 / 七态齐备），冲突时以它为准。

- **渲染栈**：PySide6 6.11（桌面窗口 + 系统托盘常驻，不对外开监听端口）
- **令牌真源**：`design-system/default/tokens.json`（唯一真源，改这里）
- **派生**：`src/core_system_check/ui/theme.qss`（Qt 侧生成物）、`design-system/default/tokens.css`（文档与 Web 侧导出）
- **图标**：`assets/icons/{12,16}/*.svg`（线性 SVG，无 emoji、无位图缩放）
- **机检**：`python3 cf_ui_ref.py --audit .`（要求 0 error）

---

## 一、视觉北极星

> **像质控月报的「条款号 + 达成率 + 缺项」表格密度**（参照 Linear 的克制 + Ant Design 中后台表格的行高纪律），
> **加上本产品自己的那一下：每一行判定都挂着可点开的原文片段与依据条文**。

展开成三句可验收的话：

1. **一屏一个主角**：主角是「逐条款判定表」。顶部三块数值（条款 18 / 本批达成率 / 待人工条数）是它的摘要，批次队列与证据面板是配角。任一屏只允许一个 primary 按钮（「按条款判定」）。
2. **信息密度高于普通后台**：判定表同屏约 18 行 × 5 列，行高 32px、字号 13px、表头 40px——因为科主任要在 30 分钟内逐条看完一个月的结论。
3. **每条结论可当场核对**：结论不是「不达标」三个字，而是「CS-R03｜不达标｜依据 二、三级查房制度（三）2｜第 118 行：2026-03-04 上午 王某某 查房记录……」。颜色只做辅助，文字必须自带结论。

---

## 二、色彩与语义

结论四态固定映射（颜色不单独承载含义，一律「图标 + 文字徽标 + 左边框」三重编码）：

| 判定结论 | 令牌 | 色值 | 徽标文字 |
|---|---|---|---|
| 达标 | `color.pass` | `#1F9D55` | 达标 |
| 不达标 | `color.fail` | `#C4322B` | 不达标 |
| 待人工（模型语义条款 / 口径未登记） | `color.manual` | `#C77700` | 待人工 |
| 信息（提示、说明） | `color.info` | `#1F6FEB` | 提示 |

中性层与主色：

| 角色 | 令牌 | 色值 |
|---|---|---|
| 主色（只给主按钮、选中态、焦点环） | `color.primary` | `#1F6FEB` |
| 页面底色 | `color.background` | `#F6F7F9` |
| 面板 / 卡片 | `color.surface` | `#FFFFFF` |
| 正文 | `color.text` | `#1A1D21` |
| 次要文字 | `color.text-muted` | `#6B7280` |
| 占位文字 | `color.text-placeholder` | `#98A2AC` |
| 分隔线 | `color.border` | `#E3E7EA` |
| 焦点环（主色加深一档） | `color.ring` | `#0B4CC4` |

纪律：主色不给大面积背景；徽标底色用 `-bg` 浅色令牌（浅底深字）；语义色不得挪作装饰。

---

## 三、字体与数字对齐

| 用途 | 令牌 | 取值 |
|---|---|---|
| 正文 / 标题 | `font.sans` | PingFang SC → HarmonyOS Sans SC → Source Han Sans SC → Microsoft YaHei → sans-serif |
| 条款号 / 行号 / 证据行 / 哈希前缀 | `font.mono` | ui-monospace → SFMono-Regular → Menlo → Consolas → monospace |
| 字号阶梯 | `font.size-*` | 11 / 12 / 13 / 14 / 16 / 20 / 26 / 32（正文不小于 12px） |
| 字重 | `font.weight-*` | 400 / 500 / 600（中文不用 700 以上） |

**数字对齐**：达成率、次数、时限分钟数、待人工条数、证据行号必须等宽右对齐。QSS 没有 `tabular-nums` 属性，等价做法有两种，本项目都做：

- 数值列统一用等宽字体族（`font.mono`）；
- 字体开启 OpenType `tnum` 特性：`core_system_check.ui.theme.apply_tabular_nums(font)`。

---

## 四、控件覆盖与状态矩阵

`theme.qss` 覆盖 15 类控件（基线要求十类以上）：

| 类别 | 选择器 | 默认 | 悬停 | 按下 | 焦点可见 | 禁用 | 加载 | 空 / 错 |
|---|---|---|---|---|---|---|---|---|
| 按钮 | `QPushButton`（含 `[variant=primary/danger]`） | 白底描边 | 主色描边 + 浅底 | 下沉 1px + 深底 | 2px 焦点环 | 灰字灰底 | 文案换成「跑批中…」 | — |
| 输入框 | `QLineEdit` / `QTextEdit` | 白底描边 | — | — | 2px 焦点环 | 灰底 | — | `[invalid="true"]` 红框红底 |
| 下拉 | `QComboBox` | 白底描边 | 主色描边 | — | 2px 焦点环 | 灰字 | — | — |
| 表格 | `QTableView` | 白底 + 隔行浅底 | 行浅底 | — | 2px 焦点环 | — | 骨架行占位 | 空态文案 + 下一步动作 |
| 表头 | `QHeaderView::section` | 浅底 + 12px 标签 | 深一档底 | — | — | — | — | — |
| 树 / 列表 | `QTreeView` / `QListView` | 白底 | 行浅底 | — | 2px 焦点环 | — | — | 空态文案 |
| 菜单 | `QMenu` | 白底描边 | 条目浅蓝底 | — | — | 灰字 | — | — |
| 标签 | `QLabel`（`variant` / `badge`） | 按层级 | — | — | — | — | — | — |
| 进度条 | `QProgressBar` | 浅槽 | — | — | — | — | 主色进度块 | — |
| 提示 | `QToolTip` | 深底白字 | — | — | — | — | — | — |
| 对话框 | `QDialog` | 白底圆角 | — | — | — | — | — | — |
| 勾选 | `QCheckBox` | 白底方框 | — | — | 主色文字 | — | — | — |
| 标签页 | `QTabBar::tab` | 透明底 | 浅底 | — | 焦点环 | — | — | — |
| 滚动条 | `QScrollBar` | 浅槽 | 深一档滑块 | — | — | — | — | — |
| 分组框 | `QGroupBox` | 描边 | — | — | — | — | — | — |

**七态的落点**：默认 / 悬停 / 按下 / 焦点可见 / 禁用由 QSS 保证；**加载态**是骨架行 + 顶部进度条；**空态**与**错态**是文案与下一步动作（空态：「本月还没有投递记录——把病区导出的 xlsx 拖进来，或点『从 EMR 取数』」；错态：「取数失败：401（凭据位 EMR_API_TOKEN 未配置）——已保留上次结果，点『重试』」）。

---

## 五、布局与密度

- 左侧批次队列 240px（`size.sidebar`），右侧内容区自适应。
- 判定表行高 32px（紧凑档，`size.row-compact`），可点击行 44px，表头 40px。
- 超过 200 行分页（每页 100 行），不虚拟滚动——质控员要逐条翻，分页比虚拟滚动更顺手。
- 间距走 4/8 栅格：控件间距 8px（`space.2`）、区块间距 16px（`space.4`）、大区块 24px（`space.6`）。
- 圆角 4 / 6 / 10 三档（`radius.sm/md/lg`），徽标用胶囊圆角（`radius.pill`）。

---

## 六、动效（只有三处）

| 时长令牌 | 值 | 用在哪 | 本轮 |
|---|---|---|---|
| `duration.1` | 120ms | 按钮按下 1px 位移 | 启用 |
| `duration.2` | 180ms | 面板切换（批次队列 ↔ 判定表详情） | 启用 |
| `duration.3` | 240ms | 批次详情抽屉滑入 | 预留（随抽屉任务启用） |
| `duration.4` | 320ms | 判定表 ↔ 趋势视图切换 | 预留（随趋势任务启用） |

- QSS 不支持 CSS 动画时长，动效时长统一由 `theme.motion_scale(tokens, reduce_motion)` 提供给动效代码。
- **降级开关**：`reduce_motion=True` 时四档时长归零（`prefers-reduced-motion` 的 Qt 等价物），状态变化本身保留——不靠动效表达「变了」。
- 禁止：无限循环装饰动效、用动效掩盖慢加载、动 width/height/top/left。

---

## 七、图标

- 线性 SVG，24×24 视框，12px / 16px 两档，来源 `scripts/gen_icons.py`（Lucide 几何，MIT）。
- 描边色写占位符 `currentColor`，装载时由 `theme.icon_svg_bytes(name, color=...)` 替换成令牌色值。
- **禁止 emoji 当图标**（`cf_ui_ref.py --audit` 会扫，error 级）；也不使用 PNG 缩放与 Qt 内置方块图标。
- 现有 21 个图标：pass / fail / manual / info / inbox / retry / run / export / batch / clause / evidence / ward / staff / clock / shield / chevron-right / search / filter / trend-up / hospital / settings。

---

## 八、规则与偏离

- **令牌先行**：代码里除 `0`、`1px`、`100%` 外不出现裸色值、裸字号、裸间距。QSS 模板（`theme.py` 内的 `QSS_TEMPLATE`）只写占位符，裸值只允许出现在生成物 `theme.qss` 里。
- **偏离一**：QSS 不支持 `box-shadow`，层级改用 hairline 描边 + 背景色差表达（`shadow.*` 令牌保留给导出报告与文档侧使用）。
- **偏离二**：QSS 不支持 `rem`，字号用 px（Qt 的逻辑像素，高 DPI 自适应）。
- **偏离三**：表格数值列的 `tabular-nums` 用等宽字体 + OpenType `tnum` 实现，等价于 CSS 的 `tabular-nums`。
- **七态齐备**：见第四节矩阵。

---

## 九、视觉验收

```bash
python3 cf_ui_ref.py --audit .              # 机检：0 error
python3 -m pytest tests/test_theme_tokens.py -q   # 令牌 / QSS / 图标契约
python3 -m core_system_check.ui.theme --check      # theme.qss 是否与令牌同步
```

视口：**1440×900**（主屏满数据、加载态）与 **1024×720**（窄窗口不塌）两档。Web 视口 768 / 390 本轮不适用（桌面应用无 Web 面）。

必备状态截图：满数据主屏、空态、错态、加载态，落 `docs/screenshots/`；概念目标在 `docs/concepts/视觉目标卡.md`。README 的「概念 / 实测对照」须写清两侧差距，不声称完全一致。
