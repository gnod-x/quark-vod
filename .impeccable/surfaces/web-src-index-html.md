---
version: 1
slug: "web-src-index-html"
primary_target: "web/index.html"
related_targets: ["web/src/main.tsx", "web/src/core", "web/src/state", "web/src/pages", "web/src/components", "web/src/styles"]
---

## Scope

Mode: Operate. Build path: code-led. seed: none (pinned).
"按企业控制台视觉方向重写 Quark-VOD WebUI（V3 / 3.5.0）：冷灰画布、洁白卡片、克制企业蓝；片库和搜索结果改为无图表格列表，仅作品详情页按需加载一张海报。"

## Direction contract

THESIS: 企业级影视运维控制台，以表格式片库、零列表图开销、明确的作品范围、冻结预检与可追溯任务流支持高频点播与运维操作。
OWN-WORLD: 浅色冷灰画布（#f5f6f8）、纯白工作卡片（#ffffff）、极浅边线与企业蓝（#2f5bd3）强调；深色模式采用炭黑画布（#0e1014）与亮蓝（#6b8ff0）。系统中文字体栈、4px 间距基准与数值等宽对齐。
STORY: 保留五组导航与 11 路由，用户在高密度片库表与分段页签中快速定位作品，进入详情后加载单张海报与季集片源，并在维护/任务中心核对冻结预检与执行记录。
FIRST VIEWPORT: 56px 全宽顶栏含品牌与组/页级面包屑、健康状态胶囊、主题切换与退出；左侧 232px 浅色侧栏导航与下划线式组内页签；片库首屏即为搜索栏、分段页签与无图作品数据表。
SIGNATURE: 桌面 36px / 触屏与窄屏 ≥44px 的自适应控制密度；左侧 3px 语义色条的企业描述列表（ObiStrip）与通知条；带 6px 前导圆点的状态徽标；仅在详情页按需展示的 2:3 海报卡框（200px 桌面 / 88px 窄屏缩略）。
FORM: seed: none (pinned) — 用户与计划锁定企业控制台方向、表格式无图列表及详情页单海报策略；保留单一登记范围、冻结预检、原生确认框与脏表单守卫。
MOTION: 颜色过渡 120–160ms，dialog 180ms（opacity+scale），移动遮罩抽屉 220ms（transform）；reduced-motion 去除位移与缩放。
FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance.
