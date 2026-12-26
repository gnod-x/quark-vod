# Quark VOD WebUI V4

`web/src/` 是唯一前端源码，使用 **Vite 8 + Preact + TypeScript strict**，点播及 11 个管理页面均为声明式 TSX。Preact、Signals 与开发测试依赖由 `package-lock.json` 锁定；Node 仅用于开发、类型检查、测试和构建，运行态由 Python API 提供同源静态资源。

## 构建与检查

开发环境使用 Node 22；依赖安装与浏览器回归可在隔离容器或 CI 完成，无需为生产安装 Node。3.7.0 验收在 `node:22-bookworm-slim` 内使用干净源码快照及临时依赖，验证结束后回收容器与临时依赖，正式工作树不保留 `web/node_modules`。

```sh
cd web
npm ci
npm run typecheck
npm test
npm run lint-format
cd ..
make web-build web-check
make test PYTHON=/path/to/project/python
```

`npm ci` 是唯一锁文件安装入口；不要在不同任务中并发安装同一 `node_modules`。`make web-typecheck`、`web-test`、`web-build` 和 `web-check` 分别透传 package scripts。`lint-format` 检查源码正常多行、无 tab/行尾空白、单行不超过 300 字符且有末尾换行。

Vite dev server 仅用于开发，默认代理端口使用前须确认属于自己的隔离 fixture；one 本轮使用独立 19099/19199，不占旧 18199。`/api`、`/health`、`/preheat` 与 `/play` 可代理到 `127.0.0.1:18199` 的隔离 fixture。不要将开发服务器作为生产服务或公开端口。

## 确定性资源

`web/scripts/build.mjs` 调用 Vite，将中间结果放入独立临时目录，并在 `finally` 回收。Vite 的内部 hash 不作为后端最终文件名：

1. 按 JS/CSS 相对依赖图从叶子向入口重写引用，包含字符串与反引号形式的动态 import。
2. 对替换后最终字节计算 SHA-256，以前 12 位小写 hex 生成 `admin-<slug>-<hash>.js/css`。
3. HTML 只引用相对 `admin-assets/`，无内联脚本/样式，保留静态 `<span id="footerVersion">Quark VOD</span>`。
4. 写入确定性 version-1 manifest，无时间戳；拒绝悬空引用、未 hash 原始资源名、非法文件名、未替换占位符和浏览器持久存储字符串。
5. 普通构建写入 `app/quark_vod/static/` 并仅淘汰旧合法 hash 资源；`--check` 逐字节只读比较，不写入文件。

当前为 **10 个资源（9 JS + 1 CSS）**：入口、运行时、vendor、共享 core、5 组业务和单份样式。构建门禁为 8–12，API/Hub 白名单仍允许 1–32 个；不能硬编码固定 hash 或绕过最终字节校验。`base: './'`、完整 API 路径字面量和相对资源保证 `/services/vod/` 前缀兼容。

同季锁源交互仍使用这 10 个资源：三态选集、季绑定条、零空间占位同步与换源整季勾选均在影院组内实现，不增加运行时依赖或内联脚本/样式。

## 源码职责

| 目录/入口 | 职责 |
| --- | --- |
| `main.tsx`、`index.html` | Preact 装配、认证生命周期、路由懒加载、静态版本降级锚点 |
| `core/http.ts`、`sequence.ts`、`hooks.ts` | 唯一 HTTP 客户端、会话/请求序列、每 key 取消与页面卸载隔离、dirty hook |
| `core/base.ts`、`model.ts`、`errors.ts`、`format.ts` | 同源前缀、安全路径、路由/状态/21 操作名、统一后端错误码、脱敏与 Cron 等格式化 |
| `state/` | 内存会话、主题、路由/离开守卫、瞬态反馈、确认框、后台任务与跨页作品查询 |
| `types/api.ts` 与页内接口 | 共享协议与各页精确 API 类型；不以 `any` 绕过边界 |
| `components/` | Shell、连接、Toast、BusinessDialog、保留表单的 DialogDisclosure、MoreActions、ObiStrip、Gauge、ResponsiveTable、ReportViewer、InlineNotice |
| `pages/cinema/` | 片库/详情、海报降级、季集、查源/换源、任务恢复和试播，以及孵化/追更日历 |
| `pages/enhance/` | 单一作品范围、28 能力、参数编辑、冻结预检、识别记忆和跳过规则 |
| `pages/tasks/` | 执行记录、深链详情、阶段事件、计划/AI 设置、转存状态筛选、受保护重置和冻结核验恢复 |
| `pages/storage/` | 服务能力/巡检/活动全景、存储标尺、到期、保护与黑名单 |
| `pages/settings/` | 集成偏好、Sources CAS、通知只写设置、账号与五维搜索诊断 |
| `styles/00`–`07`、`cinema-media.css` | 方案 A Token、基础、统一 `.mast` 壳层、组件、业务、响应式、统一交互、影院与客厅影院重构样式；合并为单个确定性 CSS |

旧命令式 `.js` 页面和 DOM 初始化器已被 TSX 实现替代；不要创建第二套隐藏旧页面、注入 HTML 或依赖持久 DOM 作为业务状态。

待上架与追更页使用带数量的吸附页签，每次显示一个列表；切换不请求 API，滚动中切换返回目标列表开头，刷新保留当前页签。手机检查详情/查看安排按钮位于作品标题右侧，继续复用 `DialogDisclosure`。布局与无写入行为通过 `tests/verify_staging_ui.py` 在 Chromium/WebKit 验证。

任务中心使用“执行记录 / 计划设置”吸附页签；长列表中可直接到计划与 AI 设置，切换后回到目标区域开头，重新读取配置保留当前视图。手机任务名称旁显示“查看详情”，摘要、状态与结果在下方展开；详情继续沿用 `#tasks/<id>` 与原生底部抽屉。通过 `tests/verify_tasks_mobile.py` 检查长记录、触控按钮、键盘、滚动定位与只读切换。

空间与保护的手机分组页签在长页面中吸附于全局顶栏下；切换运行与空间/到期与保护时回到页面顶部。到期与保护页可直接跳转到到期队列、作品保护和坏源黑名单，三个列表的行操作与作品/分享名并排显示。跳转只滚动当前页面，不请求 API；延期、保护标记和黑名单操作继续走原服务端协议。

影院本地片名/分类、候选筛选、季集范围、转存筛选、作品查询和维护能力采用限定列表范围的 `.list-filter-bar`。吸顶条与配置/任务分节页签保留不透明主题背景；包内文件页签及识别记忆查询使用弹窗内部 `.dialog-filter-bar`，高度不超过 500px 时页面筛选回到正常流。搜索另在 `#cinemaSearchSheet` 内展示完整反馈；页面直接子元素的留白规则排除全部 `dialog`。手机输入、安全区、抽屉内部滚动和弹窗背景锁滚动见[筛选与 H5 布局](../docs/filter-mobile-layout.md)。

## 追更与存储诊断

影院「我的追更」由 `pages/cinema/Following.tsx` 和 `styles/following.css` 实现。作品列表沿用发现接口的在看与已保存剧集、综艺，按类型和作品 ID 去重，保留服务端顺序。列表成员身份无法证明自动任务已开启。共用管理入口在页头，整行进入季集，返回恢复焦点与滚动位置。

首次切换到「追更日历」时读取 `/api/admin/staging`。日历展示返回范围内的所有季，按浏览器本地日期先显示今天和后续日期，再倒序显示历史日期，待确认日期在最后。同日保留服务端顺序，常见时段仅作参考。两个页签各自刷新当前视图，失败时提供重试，刷新失败仍可查看原日历。通过 `web/test/following.test.tsx` 和 `tests/verify_following_ui.py` 检查日期分组、异常与空态、海报比例、吸顶和返回定位。

管理区的待上架与追更页使用 `/api/admin/staging` 的全表汇总与最多 500 行的两个独立列表。无统计数据时显示破折号。季详情展示上次尝试、退避和待交付状态，错误码由 `core/model.ts` 映射为中文。

到期与保护页展示登记大小、归属证据和后继任务。保护及未决记录弹窗只读取已加载的数据。转存详情仅展示有限的阶段记录，`manual_review` 为真时保留查看和置顶，禁用预热和重置。由 `verify_storage_governance_ui.py`、`verify_transfer_recovery_ui.py` 和 `verify_staging_ui.py` 验证控件状态及窄屏焦点恢复。

## 状态与安全流程

- 管理 token 只在内存，提交连接立即清空输入；不写浏览器存储、Cookie、URL 或 DOM 属性。退出/重连旋转 epoch 并中止旧请求，旧 401 不能断开新会话。
- 页面统一通过 `usePageScope().request<T>`，相同 sequence key 的后到请求使旧请求失效；卸载 abort 全部请求。作品范围额外以 generation 隔离跨季、跨作品和已失效预检。
- dirty 登记以独立子节 ID 和所属路由页聚合；保存或卸载一节不能清除其他节草稿或待核对结果。
- 三组 11 个管理路由和点播主视图 `#cinema` 共用 `state/router.ts`。保留 `#tasks`、`#storage`、`#settings` 别名和 `#tasks/<run-id>` 深链。任务详情通过浏览器前进、后退进出，顶部关闭按钮返回任务列表并替换当前历史条目。离开有未保存内容的页面使用统一 Dialog。
- `visitCinema()` 为栏目、搜索和作品详情添加历史条目。浏览器只接收索引和规范化 hash，`state/cinemaHistory.ts` 在内存中保留最近 50 条离开的影院视图。返回时恢复筛选、排序、滚动与焦点，从作品详情还可返回原搜索结果。关闭搜索使用浏览器后退，清除搜索同时清空关键词。选季、选集与切版本不写入历史。刷新、退出或重新连接清空内存记录。
- 维护使用唯一作品/季集状态，不存在第二个手输季号。参数或范围变化立即作废预检；到期门禁、显式勾选、冻结 `preview_id`、revision 和 idempotency key 同时约束执行。
- 集成、自动化、通知和识别记忆保存绑定读取 revision；Sources 绑定服务器 snapshot fingerprint，服务端在注册表锁内 CAS。409 保留本地输入，重新读取必须显式放弃或人工合并。
- 通知 token 不从响应回填，成功保存清空新输入；测试只用已保存且就绪配置，429 显示 `Retry-After` 且不自动重试。更新 Cookie 提交立即清空。
- 影院切作品/季集/版本立即暂停并卸载旧视频与片源。离页的未完成任务保留内存上下文，回页恢复完整作品/任务；登出后不得恢复旧任务。网页试播仅接受同源 `/play` 并保留 BASE 前缀。
- 可见且有活动记录时任务中心低频轮询。隐藏/卸载停止页面计时器；定时任务是否运行由独立 worker 与服务端设置决定。
- 转存「核验并恢复」先获取只读冻结预检，展示原任务/候选和重复文件风险，确认后提交同一 preview、revision 与幂等 key；取消/Escape 不写入，过期后须重新核验。旧任务和对象保留，成功后显示新任务 ID，协议见[转存恢复](../docs/transfer-recovery.md)。

## 组件与可访问性

`#cinemaSearchSheet` 的搜索栏由 `07-plan-a.css` 统一排版。标签使用 `:focus-within`，放大镜与输入文字共用一圈内收的焦点线。输入框和实心搜索按钮在窄屏也保持同行、等高和 10px 间距。详情以作品卡开始，浏览器后退恢复来源，前进不会重复提交点播。

视觉以 `DESIGN.md` 为准：方案 A（“客厅影院”）默认使用深海午夜蓝（`#101925` 主区、`#192639` 柔面、`#FFE1A9` 暖金强调、`#202434` 强调文字），并提供配套浅色主题。按钮与管理面采用极淡发丝线分隔、无框大数字 KPI 与 `.inset` 柔面卡片。

全站统一 76px `.mast` 顶栏（左侧标志与 `今日 / 片库 / 发现 / 追更`，右侧 `搜索 / 管理 / 主题 / ⊞ 全部功能`）。点播 `今日` 采用无框全幅 Hero 与两行 `1.86:1` 横图栏目，`片库` 与 `发现` 使用 5 列 2:3 竖版海报网格，`搜索` 收口至 `#cinemaSearchSheet` 搜索弹层，活跃任务/播放状态显示底部居中浮条 `#dock`。管理工作台采用 190px 3 组左侧栏、`#admin` 总览首页（“今晚，让影片准备好”）及 730px 以下移动端四项底部导航栏 `.mobile-bottom`。

影院片库/发现/作品搜索使用 `cinema-poster-grid`，稳定 `#cinemaLibraryTable`/`#cinemaSearchTable` 保留为语义列表 ID；网盘直搜、候选源和包内文件使用无图分隔列表。海报 2:3、12px 圆角，整页桌面五列、961–1220px 四列、361–960px 三列、320–360px 两列。最宽 560px 宽的搜索弹窗以容器查询排两列，结果区达到 440px 时三列；文字封面用卡片容器单位适配首字与片名。真实海报与六种确定性文字封面混排，失败沿用同一回退。图源、lazy/async/no-referrer 与 CSP 继续受约束。详情保留 `#cinemaPoster` 与唯一可见 `#cinemaSeason`，顶栏仅在真实首页 Hero 可见时叠放渐变。普通表格接入 `ResponsiveTable`，持续状态用 `InlineNotice`，瞬态反馈用 Toast。

普通搜索、AI 扩搜和网盘直搜使用独立 `searchNotice`，在 `#cinemaSearchMessage` 显示加载/失败与必要补充信息，错误不会落到模态弹窗背后的页面。新请求清除旧结果，失败保留关键词；`editKeyword()` 取消旧搜索并清除反馈、结果和纠错元数据，空输入恢复最近片目。重开失败的搜索清除旧错误、保留关键词，成功结果保留；刷新片库在请求开始时复位搜索状态，显式清除还会清空关键词。搜索专用 AbortController 与现有 list generation、per-key scope 共同隔离迟到响应，取消不会中止独立的片库读取；普通成功数量仅在结果标题展示。关闭或卸载取消搜索输入的延迟移焦。`Shell` 将桌面功能面板与手机抽屉的 Tab 循环、背景 inert 和关闭回焦统一处理，`aria-controls` 指向实际面板。按钮最小高度以 `--control-min-height` 表达：默认 44px，仅宽于 730px 的精细指针允许 36px。实心选中态和文字选择统一使用动作背景/文字色对。

确认框使用原生 `<dialog id="confirmDialog">` 及稳定 Accept/Cancel ID，包含业务对象、范围/标识、后果和具体动词。重读未保存输入用 normal，取消保护/换源/强制重置等风险动作用 danger。支持取消、Escape、焦点约束与回退。

全站详情、编辑与检查结果复用 `BusinessDialog`，桌面居中、720px 及以下底部抽屉，关闭按钮、Escape、遮罩及焦点回退一致。`DialogDisclosure` 以 `<id>Trigger` 打开 `<id>Dialog`，保留容器原 ID；字段始终挂载在原 form 内，关闭只收起且保留草稿/校验/revision。其 disabled 字段组不包含关闭入口，保存期间可返回页面。原生 invalid 事件和任务提交的 `revealInvalidField` 主动打开首个无效字段窗口。自动化的计划总览仍可折叠，各任务与 AI 分别编辑；通知主要设置保持直接可操作。异步统计/诊断保留最近结果和错误入口，不因关闭重复提交。页面映射与本轮证据见[统一管理交互](../docs/management-interactions.md)。

顶栏吸附页面顶部，桌面内容区从固定侧栏右侧开始；锚点滚动预留顶栏高度和间距。960px 以下导航使用遮罩抽屉，不推动正文，支持 Escape、焦点约束、返回焦点和页面滚动位置保留；720px 以下单列表单与记录卡；320px 仍保留所有操作。精细指针桌面控件至少 36px，触屏/窄屏目标至少 44px，并支持可见键盘焦点、语义状态文字和 reduced-motion。

## 验证与发行边界

`verify_ui_style_fixes.py` 在 Chromium 和 WebKit 检查搜索栏焦点线、图标对齐、搜索弹窗与详情前进后退、栏目筛选和回焦。`verify_filter_bars_ui.py` 选中长列表第 37 部作品并验证返回后的滚动位置。`verify_cinema_history_ui.py` 从片库别名进入，重复检查最近片目、详情内搜索和未保存设置的后退确认。`web/test/cinema-flow.test.tsx` 检查搜索恢复、后台任务、重复提交与会话清理。

```sh
PYTHONPATH=app python tests/verify_unified_ui.py
PYTHONPATH=app python tests/verify_cinema_wiring.py
PYTHONPATH=app python tests/verify_workbench_ui.py
PYTHONPATH=app python tests/verify_workbench_preview_races.py
PYTHONPATH=app python tests/verify_ui_state_races.py
PYTHONPATH=app python tests/verify_shell_components.py
PYTHONPATH=app python tests/verify_sticky_topbar.py
PYTHONPATH=app python tests/verify_webui_refactor.py
PYTHONPATH=app python tests/verify_navigation_contract.py
PYTHONPATH=app VOD_UI_EVIDENCE=/path/to/evidence python -B tests/verify_ui_phase2.py
PYTHONPATH=app VOD_UI_EVIDENCE=/path/to/evidence VOD_UI_CAPTURE=1 python -B tests/verify_cinema_history_ui.py
PYTHONPATH=app VOD_UI_EVIDENCE=/path/to/evidence python -B tests/verify_management_interactions_ui.py
PYTHONPATH=app VOD_UI_EVIDENCE=/path/to/evidence VOD_UI_CAPTURE=1 python -B tests/verify_mobile_ui.py
PYTHONPATH=app python tests/verify_workbench_live.py
```

Chromium 使用合成凭据/状态/媒体。矩阵要求 1440 / 1024 / 820 / 768 / 390 / 320 × 浅深 × 点播及 11 个管理路由；`VOD_UI_SCREENSHOTS=1` 显式保留关键截图，矩阵证据路径以测试参数为准。非 editable wheel 另用 `--runtime-python` 验证实际安装版本的 API/worker。

`verify_ui_phase2.py` 在容器 loopback 启动合成 HTTP 后端，HTML 使用生产 CSP，并读取实际构建资源；海报由浏览器本地 fixture 提供。它检查展开后的作品/选集/片源、28 项维护能力、任务计划、搜索源编辑和其余业务页，断言根节点零横向溢出、控件宽高、零 console/pageerror/HTTP 错误、无内联资源与内存令牌边界。包含影院首页海报墙、详情与管理页的浅深主题 PC/手机 PNG 及 JSON 矩阵写到 `VOD_UI_EVIDENCE`。`VOD_UI_QUICK=1` 仅用于调试 1440/390 浅色，不能代替完整验收。

`verify_mobile_ui.py` 复用同一隔离服务，需安装 Python Playwright 与 Pillow；优先使用 `VOD_BROWSER_EXECUTABLE`，否则查找 Playwright 管理的 Chromium。
默认完整运行 **536 个状态**：320/360/390/430/768/820/1024/1440px 双主题全部路由共 264 状态（包含管理首页），另有 Chromium min12/text115/text130 四个手机宽度双主题和 WebKit iPhone 390/430px 双主题共 140 状态；另外在上述 44 组视口/主题/字体组合中各检查查包内弹窗、候选更多对齐与换源弹窗，共新增 132 状态。
使用 16/30/20 条片库/追更/发现合成记录、缺年份评分、长中文/连续英文标题、坏图、不同自然比例海报、无图详情与画质徽标。
可复用的 `tests/mobile_layout_checks.js` 检查卡片相交、卡片子元素边界、2:3 比例、文字封面与徽标重叠、非预期文字裁切、同行标题与控件对齐，以及季/版本控件错行。
允许有完整行的省略号和 line-clamp；继承页面零横向溢出、触控尺寸、CSP 和内存令牌检查。
字号场景通过外部同源测试样式表逐节点模拟文本放大，不是页面缩放或物理 Android 字体膨胀；每次切页还原基准，并逐节点断言字号/行高确为 115% 或 130%，避免复用节点累乘。min12 使用 Chromium profile 的真实最小字号偏好；WebKit 保留 iPhone UA、DPR 与触摸参数，不能代替物理 Safari 验收。
`VOD_UI_CAPTURE=1` 保存 19 张 PNG 联系表：11 张默认矩阵与 text130/WebKit 各四张片库、追更、详情和文字封面详情；包含浅深主题与相应手机宽度，截图按 CSS 像素输出以避免 DPR 裁图。详情保留完整页面，其余页保留首屏。
`VOD_UI_WIDTHS=320,390`、`VOD_UI_SCENARIOS`、`VOD_UI_SCENARIOS_ONLY=1`、`VOD_UI_SCENARIO_WIDTHS` 仅供局部调试，不得用于完整验收时缩减矩阵。

Python 包包含已生成资源、TS/TSX 源码及锁文件，不包含 `node_modules`、构建缓存、证据或真实凭据。无 Node 或未安装 Vite 的 sdist 离线 Python 回归跳过前端重建，不能误称其已验证前端构建。API/worker、wheel/sdist、受限容器、实际代理与设备播放各有独立门禁，见[验收记录](../docs/web-ui-acceptance.md)。

## V4 点播流程与列表

当前开发重构围绕找片、选集、转存和播放。`CinemaPage.tsx` 负责呈现，`useCinema.ts` 是唯一影院交互实现，`types.ts` 定义 DTO，`PlaybackStatus.tsx` 解释当前阶段与播放入口。同步 operation ref 在首次点击即占用；结束只释放自己持有的操作，切范围作废旧操作。智能链在同一门禁中检索首个候选并提交，不会自动遍历失败源。任务活动期间阻止重复提交，仍允许切集浏览和恢复后台任务。

候选匹配不等于已验证；服务端 `ready` 后可网页试播，`preserved` 明确保留旧入口且未重验，也不把四步条标为已完成。轮询失败使用独立 `pollError`，保留最后服务端状态；未知云写不得自动重试。点播进度以四个真实阶段标记，不显示估算百分比。网页媒体错误与剪贴板拒绝都有本地反馈。桌面选择/状态并列（1024px 保留主从两栏），960px 及以下状态紧随操作、先于候选列表。就绪后主动作切换为「立即试播」，智能点播降为次动作；换源与复制收进每行「更多操作」。

候选分享与包内文件共用画质解析：4K 使用强调色；普通高清优先展示后端 label 中的具体清晰度或尺寸；缺省画质显示「未标注」。已保存文件缺省画质时只保留「已保存」标签。网盘直搜沿用相同三类色调，但保留完整 label 与悬停提示；画质标注不代表文件已实测。

任务计划使用舒展无框分隔行，Cron/超时与 AI endpoint/模型字段按需打开编辑窗口。校验失败会打开字段所在窗口、聚焦首个无效字段并保留输入；隐藏字段不能无反馈地阻断保存。设置采用统一工作面、整行入口与舒展两列字段网格，保存栏明确显示 dirty 状态。

转存页由 `pages/tasks/TransfersPage.tsx` 渲染，专用规则集中在 `styles/transfers.css`。「筛选总数」来自响应的 `total`。就绪、处理中、需核验只统计本页，需核验还包括可恢复及需人工检查的记录。列表与详情沿用共享表格和原生弹窗。筛选、分页、展开及长标题的布局见[筛选与 H5 布局](../docs/filter-mobile-layout.md)。

影院改版保留三组 11 个管理路由及点播主视图、稳定 ID、内存态会话、同源 CSP 和 API 语义。识别记忆结果使用可收缩单列网格，完整文件名允许换行。宽于 730px 的精细指针控件至少 36px（含 `a.button` 与行内 disclosure），触屏与窄屏至少 44px。复选框由完整标签提供点击区域。

`tests/verify_ui_compact.py` 验证现代工作台舒适间距、无框指标、节点与候选行，安全、尺寸、零溢出门槛保留。`tests/verify_ui_phase2.py` 覆盖首页海报混排、单套选季及合成数据下的完整点播交互。3.7.0 已通过 58 项 Vitest、289 项多视口双主题 Chromium 矩阵、88 项现代舒适度检查，18 张截图已逐张人工审阅；结果口径见[验收记录](../docs/web-ui-acceptance.md)。

## 影院就近操作反馈

候选分享的「查包内」即时打开原生 `#cinemaFiles`：检查中、匹配、缺失和失败均在弹窗呈现，关闭仅收起弹窗，候选行徽标与缺失文件门禁保留。包内文件点播会关闭弹窗；切作品、季集、版本会作废检查并关闭弹窗。`#cinemaReplacement` 收集换源原因，提交继续叠加既有危险 `#confirmDialog`；取消危险确认回到换源按钮，提交成功关闭换源弹窗。

业务弹窗桌面居中，720px 及以下为最高 85dvh 的底部抽屉；头部固定于滚动内容上方，主体独立滚动，保留安全区、关闭按钮、Escape、遮罩关闭及触发控件焦点回退。入场桌面 180ms 缩放透明度、手机 220ms 位移透明度，reduced-motion 仅透明度。更多操作用独立 flex 容器对齐，手机改为等宽两列，候选动作使用至少 44px 的柔和表面。

点播提交成功和失败使用全局 Toast，提交后在需要时滚动到点播进度，遵循 reduced-motion。复制同时保留本地通知与 Toast；局域网 HTTP 缺少 Clipboard API 时，通过无内联样式的隐藏 textarea 与 execCommand 降级，失败如实提示。CSP、稳定 ID、后端协议和危险确认步骤不变。

`tests/cinema_dialog_checks.py` 复用关闭/Escape/遮罩、焦点回退、嵌套危险确认取消和按钮中线差 ≤1px 的断言；默认矩阵使用 80 条候选分享。`VOD_UX_SCREENSHOTS` 可指定精简截图目录，仅输出 390px Chromium/WebKit 的浅深主题弹窗与更多操作共 12 张。

完整门禁不设置 `VOD_UX_SCREENSHOTS` 或 `VOD_UI_CAPTURE`。Playwright 1.56 的 WebKit 截图会自行注入用于同步动画的 `body {}` 内联样式，触发严格 CSP；截图采集应单独运行并保留工具错误日志，不过滤错误、不放宽应用 CSP。截图前等待两个绘制帧，避免原生 dialog 首帧尚未合成时截到旧画面。

## 分享画像与异步预检

候选按 token 保留检查状态、画质分布、季覆盖和截断标记。仅当服务端明确返回 `batch_inspect_available === true`，才非阻塞预检首批 5 条未检查且非已保存候选；工具栏可继续后 5 条、仅看有匹配及显式按画质排序。批次独立于同步操作门禁，范围切换/卸载使用 generation 与 AbortController 作废，逐 token 版本防止旧批次覆盖较新的手动检查。旧 fixture 不含能力标记时不会额外请求。

`#cinemaFiles` 保留原稳定 ID 和焦点/关闭协议，展示公共 DTO 汇总、全包/本季清晰度及截断提示；默认匹配列表补充路径与时长，页签可切只读目录树，支持方向键/Home/End。树仅列画质、名称、大小、时长与匹配或过滤原因。网盘直搜 token 行提供“查包内”，在 `#cinemaRawFiles` 展示同一汇总与树，结果回填原行。新搜索与浏览切换清理原始检查。实现组件集中在 `pages/cinema/ShareProfile.tsx`，协议见[分享画像](../docs/share-profile.md)。

`cinema-flow.test.tsx` 覆盖原画质契约、新计数/时长/季格式、Top-5 与继续批次、同步操作互不阻塞、逐 token 状态、范围/卸载取消、手动优先、排序/筛选及两类只读弹窗。`tests/verify_share_profile_ui.py` 复用生产 CSP 与本地 fixture，对 1440/1024/820/768/390/320px 浅深主题的四类状态检查页面与弹窗零溢出、控件尺寸、无内联/持久凭据及焦点返回。

## 同季锁源与占位

`Catalogue.season_lock` 驱动 `#cinemaSeasonLock` 的画质、入库/已播与已转存计数及来源轨道。选集按钮保留 `aria-pressed`，使用 `.episode-saved` 与 `.episode-in-library` 区分已转存/待点播占位，配合文字图例和状态 aria-label。旧响应缺少新字段时兼容。

候选“更多”和 `#cinemaFiles` 顶部的“仅入库本季占位”调用 `POST populate-season`，复用 operation 门禁。剧集换源的 `#cinemaApplySeason` 每次打开默认勾选，取消时发送 `apply_season:false`；完整 label 可点击并保留危险二次确认。`poll` 首次 ready 与占位成功通过独立 `cinema:catalogue-refresh` 静默更新片目，仅匹配原作品/季/版本/generation 的结果生效，不清 job、候选和播放器，失败不改变任务态。

协议、偏好降级与保护边界见[同季锁源与零空间占位](../docs/season-consistency.md)。前端业务回归在 `cinema-flow.test.tsx`，浏览器新增 `tests/verify_season_consistency_ui.py`，使用生产资源与 CSP 检查六宽度双主题、三态/季锁条、占位刷新、换源勾选和焦点回退，截图由 `VOD_UI_EVIDENCE` 指定。原画像、全站与移动端验收脚本继续作为回归入口。
\n配置页的分节定位、高级驱动维护、账号/驱动双状态、检测历史归属、公共离页保护与焦点恢复统一见 [管理交互](../docs/management-interactions.md)。本轮结果与既有发行基线分开记录，不以 UI 测试追认生产部署。\n
