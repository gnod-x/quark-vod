---
version: 1
slug: "web-src-index-html"
primary_target: "web/index.html"
related_targets: ["web/src/main.tsx", "web/src/core", "web/src/state", "web/src/pages", "web/src/components", "web/src/styles"]
---

## Scope

Mode: Operate. Build path: code-led. 以作品、季集、真实候选和点播状态支撑高频的找片、选集、转存与播放流程。沿用现有 11 页、安全语义、无图片库和详情单海报；本轮承接用户选定的“片场详情”媒体方向，以原型视觉语言更新应用样式，不搬入合成演示数据。

## Direction contract

THESIS: 让媒体浏览成为工作台的视觉中心，同时保留五组业务入口；作品与当前操作在页面上保持清楚、连贯。
OWN-WORLD: 雾灰绿画布（#f2f3ee）、纸白表面（#fbfcf8）、墨绿黑（#172422）、森林绿主动作（#24463d）和灰绿分隔构成浅色主题。深色使用森林绿表面和青绿主动作；森林绿强调当前导航，青绿承担键盘焦点。采用系统中文无衬线、克制边框和较小圆角。
STORY: 用户从无图作品列表找到作品，打开详情后选择季集、核对候选源的真实状态，再执行可用操作；其余设置、任务与维护工作流继续保留。
FIRST VIEWPORT: 68px 桌面顶栏并列品牌、五组横向导航和状态操作；工作区居中，影院页以大标题、搜索和轻分隔作品表格展开。详情展示一张按需加载海报、作品资料与季集；选择和点播状态并列，候选占满下一行。900px 以下导航改用遮罩抽屉，720px 以下工作区单列。
SIGNATURE: 通过实在的状态文字、语义颜色和就近动作说明候选核验、择源及播放准备；未知和读取失败不包装为成功，不显示假百分比。所有原有路由守卫和受保护操作继续有效。
FORM: 媒体浏览产品方向；源参考为 `docs/design-references/green-concepts-20261130/concepts/media/`。原型中的作品名、画面、数字、状态和日期均为合成材料，不进入真实页面。
MOTION: 维持已有操作反馈与响应式抽屉节奏；尊重 reduced-motion，页面不自动滚动打断选集。
FINISH: 以实际源码、浅深主题和目标视口的浏览器检查为准；本设计契约不代表部署或真实云写、播放验收。
