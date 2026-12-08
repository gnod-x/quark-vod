---
version: 1
slug: "web-src-index-html"
primary_target: "web/index.html"
related_targets: ["web/src/main.tsx", "web/src/core", "web/src/state", "web/src/pages", "web/src/components", "web/src/styles"]
---

## Scope

Mode: Operate. Build path: code-led. 用户已明确选定现代影音站与无框管理工作台，本轮将候选分享的详情/检查窗口交互推广至其余管理模块。保留五组11页、现有视觉、业务身份、安全协议和稳定ID；合成海报仅在浏览器fixture。

## Direction contract

THESIS: 影院让作品海报主导浏览；管理页用干净留白、柔和控件和发丝线让任务清楚可操作。
OWN-WORLD: 白色主面、F8FAFC侧栏、F1F5F9柔控件、深海青主动作；深色0C1015/090C10/141A22与2DD4BF。系统中文字体、20–24px主容器留白、24px无框KPI、舒展分隔行。
STORY: 搜索与四分类海报墙 → 单作品Hero → 唯一选季与数字选集 → 四步真实点播状态 → 同源试播。管理页保留摘要与主动作，按需打开详情、编辑和检查窗口；手机为底部抽屉，关闭保留草稿，危险确认沿用原流程。
FIRST VIEWPORT: >960px固定236px侧栏收纳11页、54px顶栏，无重复正文导航。影院搜索和分类后展示5–6列2:3海报，390px三列、320px两列；详情作品与点播进度并排。窄屏遮罩抽屉及轻同组页签，单列详情。
SIGNATURE: 真实海报与六色确定性文字封面协调混排；整张海报点击、hover上浮3px与柔阴影。缺失、失败或未知状态仍清楚可操作，不伪造播放与百分比。
MOTION: 150–200ms操作反馈；不编排管理页入场。reduced-motion取消位移缩放。
FINISH: 真实浏览器检查桌面/手机、浅深主题、关闭与焦点、草稿/409、隐藏字段校验、异步结果和任务历史；Node22类型/行为/确定性资源门禁与安装态验证。历史3.7.0发行与本轮源码结果分别记录在docs/web-ui-acceptance.md，不以源码修改追认生产升级。
