---
version: 1
slug: "web-src-index-html"
primary_target: "web/index.html"
related_targets: ["web/src/main.tsx", "web/src/core", "web/src/state", "web/src/pages", "web/src/components", "web/src/styles"]
---

## Scope

Mode: Operate. Build path: code-led. 用户要求在 one 重构 WebUI，确认高频流程为“找片、选集、转存和播放”。沿用无图列表、详情单海报、十一页与安全语义，替换旧企业控制台的浅色导航和分散任务反馈。

## Direction contract

THESIS: 找片、选集、转存和播放构成同一条可见的操作流程，每次点击都在操作附近说明当前阶段和下一步。
OWN-WORLD: 深蓝导航（#152334）、冷白工作区（#f4f7fa）、白色操作面板、克制蓝色主按钮（#2c62cc）；系统中文字体、完整边框、前导语义图标与清楚的标题层级。
STORY: 保留五组与十一页，用户搜索作品、确认季集、提交选源，持续看见进度；就绪后自行选择网页试播或 Jellyfin。保留原入口、读取状态失败与转存失败分别表达。
FIRST VIEWPORT: 顶部精简品牌与连接状态；左侧 216px 深蓝分组导航；片库首屏含标题、宽搜索栏、分类与无图作品列表。详情使用 96px 单张海报，季集与主操作紧接其后；桌面任务面板在右，手机紧随主操作、排在候选列表之前。
SIGNATURE: 连续的智能择源反馈从检索切到提交再到服务端阶段，按钮即时回应；真实状态面板始终就近，无假百分比，播放入口只在服务端返回后出现。
FORM: 放映日程，方向列表第 6 项，seed:8c2d050a7eda8fcc。Operate，code-led；无额外位图素材。
MOTION: 操作状态立即更新；颜色与按压反馈 120–160ms，抽屉保持既有 220ms；不自动滚动打断选集，reduced-motion 去除位移。
FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance.
