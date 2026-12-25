# 设计系统主文件：核心制度执行核查系统

> **规则**：本目录的令牌是唯一真源。界面代码只读令牌，不写裸色值 / 裸字号 / 裸间距。
> 完整规范见 [`../../docs/DESIGN.md`](../../docs/DESIGN.md)；硬约束见 `uis/UI_BASELINE.md`。

---

## 一、文件结构

| 文件 | 角色 | 谁生成 |
|---|---|---|
| `design-system/default/tokens.json` | **唯一真源**：颜色 / 字体 / 间距 / 圆角 / 动效时长 / 控件尺寸 | 人工维护 |
| `design-system/default/tokens.css` | CSS 侧导出（文档与 Web 参照用） | `python -m core_system_check.ui.theme --tokens-css …` |
| `src/core_system_check/ui/theme.qss` | Qt 侧样式表（15 类控件） | `python -m core_system_check.ui.theme --out …` |
| `assets/icons/{12,16}/*.svg` | 线性 SVG 图标集（21 个） | `python3 scripts/gen_icons.py` |
| `docs/DESIGN.md` | 视觉北极星 / 信息层级 / 表格密度 / 七态矩阵 | 人工维护 |

改令牌的正确顺序：改 `tokens.json` → 重新生成 `theme.qss` 与 `tokens.css` → 跑 `python -m core_system_check.ui.theme --check` 确认没有漂移。

---

## 二、设计基线（本轮取值）

生成器给出的通用建议（衬线正文字体、深色主题、通用蓝主色）已按医院场景覆盖条款改写，改写结果如下：

| 项 | 生成器通用建议 | 本项目取值 | 理由 |
|---|---|---|---|
| 主色 | `#2563EB` 一类通用蓝 | `#1F6FEB` | 只用于主按钮、选中态、焦点环；判定结论四态另有固定色 |
| 语义四色 | 单一 destructive | 达标 `#1F9D55` / 不达标 `#C4322B` / 待人工 `#C77700` / 信息 `#1F6FEB` | 与判定结论一一对应，颜色不单独承载含义（另有文字徽标） |
| 背景 | `#F8FAFC` 冷白 | `#F6F7F9` 底 + `#FFFFFF` 面板 | 长时间盯表格不刺眼；层级靠 hairline + 轻色差 |
| 正文 | `#1E293B` | `#1A1D21`（次要 `#6B7280`，占位 `#98A2AC`） | 不用纯黑 |
| 正文字体 | Playfair Display 等衬线西文 | PingFang SC → HarmonyOS Sans SC → Source Han Sans SC → Microsoft YaHei | 院内终端的中文系统栈，不联网加载字体 |
| 等宽字体 | — | ui-monospace → SFMono-Regular → Menlo → Consolas | 条款号 / 行号 / 证据行必须纵向对齐 |
| 字号 | 16px 起 | 11 / 12 / 13 / 14 / 16 / 20 / 26 / 32，正文不小于 12px | 核查类界面信息密度高 |
| 圆角 | — | 4 / 6 / 10（徽标胶囊） | 三档封顶 |
| 动效时长 | — | 120 / 180 / 240 / 320ms，只用前两档 | 动效不超过三处 |
| 焦点环 | — | `#0B4CC4`，2px | 主色加深一档，与相邻色对比 ≥3:1 |

---

## 三、三条不可谈判（来自 `uis/UI_BASELINE.md`）

1. **令牌先行**：代码里除 `0`、`1px`、`100%` 外不出现裸值。QSS 模板只写 `{{color.primary}}` 占位符，真实色值在生成时才出现。
2. **一屏一个主角**：主角是逐条款判定表；顶部三块数值是摘要；每屏只允许一个 primary 按钮。
3. **七态齐备**：默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错。缺一态就是没做完。

---

## 四、Qt 侧实现要点

- QSS 没有 CSS 变量，也没有 `box-shadow`、`rem`、`tabular-nums`：
  - 变量 → `theme.py` 字典 + 模板占位符注入；
  - 阴影 → hairline 描边 + 背景色差；
  - 字号 → px（Qt 逻辑像素，高 DPI 自适应）；
  - 等宽数字 → 等宽字体 + OpenType `tnum`（`theme.apply_tabular_nums`）。
- 表格一律 `QTableView` + `QAbstractTableModel`，不用 `QTableWidget` 逐格塞。
- 图标一律 SVG，不用 emoji、不用位图缩放、不用 Qt 内置方块图标。
- 窗口尺寸走布局管理 + `QSizePolicy`，不写死像素；高 DPI 保持 Qt6 默认开启。
- 降级开关 `reduce_motion=True` 把四档动效时长归零（`prefers-reduced-motion` 的等价物），状态变化本身保留。

---

## 五、验收

```bash
python3 ../cf_ui_ref.py --audit .                    # 机检：0 error
python3 -m pytest tests/test_theme_tokens.py -q      # 令牌 / QSS / 图标契约
python3 -m core_system_check.ui.theme --check        # theme.qss 与令牌是否同步
```
