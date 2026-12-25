# UI 选型包

- 场景：医院质控核心制度核查桌面工作台
- 渲染栈：pyqt
- 生成方式：`cf_ui_ref.py --brief`，数据源 `uis/SOURCES.json` 与 `uis/*/data/`
- 硬约束：[`uis/UI_BASELINE.md`](../uis/UI_BASELINE.md)

## 一、栈的判断

Qt / PySide6：Qt 默认样式是本项目「像半成品」的最大来源。必须提供 theme.qss 覆盖 10 个以上控件，令牌用模板注入；做不到就改本地 Web 工作台。

## 二、视觉方向候选

**Inclusive Design**（`inclusive-design`，General，复杂度 Low）
- 关键词：Accessible, color-blind friendly, high contrast, haptic feedback, voice interaction, screen reader, enhanced contrast targets, universal
- 适用：Public services, education, healthcare, finance, government, accessible consumer, inclusive
- 禁用场景：None - accessibility universal
- 效果与动效：Haptic feedback (vibration), voice guidance, focus indicators (4px+ ring), motion options, alt content, semantic
- 令牌建议：--contrast-ratio: 7:1, --font-size: 16px+, --keyboard-accessible: true, --sr-test-required: true, --wcag-target: enhanced, --color-symbols: true, --haptic: enabled
- 可访问性要求：risk:low|requires:contrast-text-4.5,keyboard,visible-focus,reduced-motion

**3D Product Preview**（`3d-product-preview`，General，复杂度 High）
- 关键词：360 product view, rotatable, zoomable, touch-to-spin, AR preview, product configurator, interactive 3D model
- 适用：E-commerce, furniture, fashion, automotive, electronics, jewelry, product configurators
- 禁用场景：Content-heavy sites, blogs, dashboards, low-bandwidth, accessibility-critical
- 效果与动效：Drag-to-rotate, pinch-to-zoom, spin animation, AR placement, material switching, smooth orbit controls
- 令牌建议：--canvas-bg: #F5F5F5, --hotspot-color: #3B82F6, --loading-spinner: primary, --rotation-speed: 0.5, --zoom-min: 0.5, --zoom-max: 2
- 可访问性要求：risk:low|requires:contrast-text-4.5,keyboard,visible-focus,reduced-motion

**Apple Native Experience**（`apple-native-experience`，Platform/System，复杂度 Medium）
- 关键词：apple native experience, native app, iOS, iPadOS, macOS, SwiftUI, UIKit, AppKit, Human Interface Guidelines, platform-aware, adaptive, semantic UI, system typography, native navigation
- 适用：Native-feeling phone, tablet, and desktop apps, productivity tools, settings, forms, lists, media and utility products, responsive web apps adopting platform-aware behavior
- 禁用场景：Liquid Glass as the defining visual treatment, visionOS spatial interfaces, decorative blur or gradients, dense dashboards needing unrelated platform conventions, or web layouts that must behave identically on every platform
- 效果与动效：Content-first hierarchy, system typography roles, 8pt-aligned spacing, restrained borders and shadows, platform-appropriate corner radii, SF Symbols-style consistent icons, adaptive light/dark appearance, purposeful 150-300ms transitions, reduced-motion and reduced-transparency fallbacks
- 令牌建议：--color-bg: semantic system background, --color-surface: grouped surface, --color-label-primary: semantic primary label, --color-label-secondary: semantic secondary label, --color-accent: platform accent, --color-separator: semantic separator, --font-body: system-ui, --space-unit: 4px, --radius-control: 10px, --touch-target: 44px, --motion-duration: 150-300ms, --focus-ring: 2px
- 可访问性要求：risk:low|requires:contrast-text-4.5,keyboard,visible-focus,reduced-motion,semantic-controls,44px-targets

## 三、配色候选（需按 UI_BASELINE 第四节覆盖）

**Financial Dashboard**：主 #0F172A / 强调 #22C55E / 底 #020617 / 文字 #F8FAFC / 边框 #334155
- 说明：Dark bg + green positive indicators
**Analytics Dashboard**：主 #1E40AF / 强调 #D97706 / 底 #F8FAFC / 文字 #1E3A8A / 边框 #DBEAFE
- 说明：Blue data + amber highlights [Accent adjusted from #F59E0B]

## 四、字体候选

**Neumorphism Mobile (Plus Jakarta Sans + System)**（Geometric Sans (System Fallback)）：标题 Plus Jakarta Sans / 正文 Plus Jakarta Sans
- 调性：neumorphism, soft ui, monochromatic, cool grey, minimal, physical, depth, ceramic, system font, utility
**Minimal Swiss**（Sans + Sans）：标题 Inter / 正文 Inter
- 调性：minimal, clean, swiss, functional, neutral, professional
- 中文必须落到 `PingFang SC / HarmonyOS Sans / Source Han Sans / Microsoft YaHei`，不联网加载中文字体。

## 五、动效候选

**Hover Micro-interaction**（强度 Subtle）：hover
- 时长 150-200ms，缓动 power1.out
- 注意：Runs on transform/opacity only so it stays on the compositor thread
**Hover Micro-interaction**（强度 Standard）：hover
- 时长 200-300ms，缓动 power2.out
- 注意：quickTo() avoids GC churn on lists with 20+ hoverable cards

## 六、必读规范条目

- `modern-web-guidance/skills/modern-web-guidance/guides/css/overflow-clipping-control.md`（Overflow Clipping Control）
- `modern-web-guidance/skills/modern-web-guidance/guides/ui-behaviors/declarative-dialog-popover-control.md`（Declarative Dialog and Popover Control）
- `modern-web-guidance/skills/modern-web-guidance/guides/ui-behaviors/platform-controls-dismiss-dialog.md`（Platform Controls Dismiss Dialog）
- Qt 项目：以上篇目是 Web 实现，取其中的信息层级、焦点与交互纪律，落到 QSS 与 QTableView 上。

## 七、参考仓库

- **现代 Qt 组件库，填补基线第八节（GPL-3.0，只可参考）**（`pyqt-fluent-widgets`，GPL-3.0）
  - 用 QSS 加自绘把 Qt 默认那种「半成品感」换掉；含可运行的 gallery，窗口、导航、设置页、对话框都有现成样子。
  - 禁区：GPL-3.0：闭源分发的院内工具只能看视觉与结构，不能把代码搬进产品；可商用的替代看 qdarkstyle（MIT）
- **现成的 Qt 深浅两套 QSS 与调色板（MIT）**（`qdarkstyle`，MIT）
  - 一份可直接加载的 darkstyle.qss，外加 colorsystem.py 与两套 palette；基线第八节要求 Qt 必须给 theme.qss，这是最短路径。
  - 禁区：暗色偏「纯黑编辑器」风格，医院场景要往基线的 #F7F8F8 / #1A1F24 拉回来；SCSS 需编译或直接取编译好的 qss
- **设计北极星 → 灰度骨架 → 三方向对比 → 真实截图评审**（`oil-ui`，MIT）
  - 唯一把「截图评审」写成硬门槛的一套：没看真实画面不算视觉验收。
  - 禁区：它的产品事实/品牌章节对内部工具是冗余的，取方向探索与评审两部分即可

## 八、下一步

```bash
python cf_ui_ref.py --design-system -p "<产品名>" --query "医院质控核心制度核查桌面工作台" --stack pyqt --out <项目根>
python cf_ui_ref.py --audit <项目根>
```
