# Quark VOD WebUI V3

`web/src/` 是唯一前端源码。3.5.2 使用 **Vite 8 + Preact + TypeScript strict**，11 个业务页均为声明式 TSX。Preact、Signals 与开发测试依赖由 `package-lock.json` 锁定；Node 仅用于开发、类型检查、测试和构建，运行态由 Python API 提供同源静态资源。

## 构建与检查

开发环境使用 Node 22；依赖安装与浏览器回归在 One 或 CI 完成，无需为生产安装 Node。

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

## 源码职责

| 目录/入口 | 职责 |
| --- | --- |
| `main.tsx`、`index.html` | Preact 装配、认证生命周期、路由懒加载、静态版本降级锚点 |
| `core/http.ts`、`sequence.ts`、`hooks.ts` | 唯一 HTTP 客户端、会话/请求序列、每 key 取消与页面卸载隔离、dirty hook |
| `core/base.ts`、`model.ts`、`errors.ts`、`format.ts` | 同源前缀、安全路径、路由/状态/21 操作名、197 后端错误码、脱敏与 Cron 等格式化 |
| `state/` | 内存会话、主题、路由/离开守卫、瞬态反馈、确认框、后台任务与跨页作品查询 |
| `types/api.ts` 与页内接口 | 共享协议与各页精确 API 类型；不以 `any` 绕过边界 |
| `components/` | Shell、连接、Toast、原生 Dialog、ObiStrip、Gauge、ResponsiveTable、ReportViewer、InlineNotice |
| `pages/cinema/` | 片库/详情、海报降级、季集、查源/换源、任务恢复和试播，以及孵化/追更日历 |
| `pages/enhance/` | 单一作品范围、28 能力、参数编辑、冻结预检、识别记忆和跳过规则 |
| `pages/tasks/` | 执行记录、深链详情、阶段事件、计划/AI 设置、转存状态筛选、受保护重置和冻结核验恢复 |
| `pages/storage/` | 服务能力/巡检/活动全景、存储标尺、到期、保护与黑名单 |
| `pages/settings/` | 集成偏好、Sources CAS、通知只写设置、账号与五维搜索诊断 |
| `styles/00`–`05` | Token、基础、壳层、组件、业务和响应式六层 CSS |

旧命令式 `.js` 页面和 DOM 初始化器已被 TSX 实现替代；不要创建第二套隐藏旧页面、注入 HTML 或依赖持久 DOM 作为业务状态。

## 状态与安全流程

- 管理 token 只在内存，提交连接立即清空输入；不写浏览器存储、Cookie、URL 或 DOM 属性。退出/重连旋转 epoch 并中止旧请求，旧 401 不能断开新会话。
- 页面统一通过 `usePageScope().request<T>`，相同 sequence key 的后到请求使旧请求失效；卸载 abort 全部请求。作品范围额外以 generation 隔离跨季、跨作品和已失效预检。
- 5 组 11 页、`#tasks`/`#storage`/`#settings` 别名与 `#tasks/<run-id>` 保留。pushState、hashchange、popstate 比较完整 tab/runId；脏表单离开使用统一 Dialog。
- 维护使用唯一作品/季集状态，不存在第二个手输季号。参数或范围变化立即作废预检；到期门禁、显式勾选、冻结 `preview_id`、revision 和 idempotency key 同时约束执行。
- 集成、自动化、通知和识别记忆保存绑定读取 revision；Sources 绑定服务器 snapshot fingerprint，服务端在注册表锁内 CAS。409 保留本地输入，重新读取必须显式放弃或人工合并。
- 通知 token 不从响应回填，成功保存清空新输入；测试只用已保存且就绪配置，429 显示 `Retry-After` 且不自动重试。更新 Cookie 提交立即清空。
- 影院切作品/季集/版本立即暂停并卸载旧视频与片源。离页的未完成任务保留内存上下文，回页恢复完整作品/任务；登出后不得恢复旧任务。网页试播仅接受同源 `/play` 并保留 BASE 前缀。
- 可见且有活动记录时任务中心低频轮询。隐藏/卸载停止页面计时器；定时任务是否运行由独立 worker 与服务端设置决定。
- 转存「核验并恢复」先获取只读冻结预检，展示原任务/候选和重复文件风险，确认后提交同一 preview、revision 与幂等 key；取消/Escape 不写入，过期后须重新核验。旧任务和对象保留，成功后显示新任务 ID，协议见[转存恢复](../docs/transfer-recovery.md)。

## 组件与可访问性

视觉以 `DESIGN.md` 为准：雾灰绿画布、纸白表面与森林绿主动作，深色主题切换为深绿表面和青绿强调；片库保持无图列表，详情只按需加载单张海报。普通交互采用标准按钮、表单、表格和 disclosure。所有表格接入 `ResponsiveTable`，窄屏呈现带字段名的记录；局部持续状态使用 `InlineNotice`，瞬态反馈使用 Toast。

确认框使用原生 `<dialog id="confirmDialog">` 及稳定 Accept/Cancel ID，包含业务对象、范围/标识、后果和具体动词。重读未保存输入用 normal，取消保护/换源/强制重置等风险动作用 danger。支持取消、Escape、焦点约束与回退。

顶栏吸附页面顶部，桌面在顶栏内横向展示五组导航；锚点滚动预留顶栏高度和间距。900px 以下导航使用遮罩抽屉，不推动正文，焦点移动保留页面滚动位置；720px 以下单列表单与记录卡；320px 仍保留所有操作。焦点、触屏/窄屏目标至少 44px（精细指针桌面至少 36px）、语义状态文字和 reduced-motion 属于验收要求。

## 验证与发行边界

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
PYTHONPATH=app python tests/verify_workbench_live.py
```

Chromium 使用合成凭据/状态/媒体。矩阵要求 1440 / 1024 / 820 / 768 / 390 / 320 × 浅深 × 11 路由；`VOD_UI_SCREENSHOTS=1` 显式保留关键截图，矩阵证据路径以测试参数为准。非 editable wheel 另用 `--runtime-python` 验证实际安装版本的 API/worker。

Python 包包含已生成资源、TS/TSX 源码及锁文件，不包含 `node_modules`、构建缓存、证据或真实凭据。无 Node 或未安装 Vite 的 sdist 离线 Python 回归跳过前端重建，不能误称其已验证前端构建。API/worker、wheel/sdist、受限容器、实际代理与设备播放各有独立门禁，见[验收记录](../docs/web-ui-acceptance.md)。

## V3 点播流程与列表

当前开发重构围绕找片、选集、转存和播放。`CinemaPage.tsx` 负责呈现，`useCinema.ts` 是唯一影院交互实现，`types.ts` 定义 DTO，`PlaybackStatus.tsx` 解释当前阶段与播放入口。同步 operation ref 在首次点击即占用；结束只释放自己持有的操作，切范围作废旧操作。智能链在同一门禁中检索首个候选并提交，不会自动遍历失败源。任务活动期间阻止重复提交，仍允许切集浏览和恢复后台任务。

候选匹配不等于已验证；服务端 `ready` 后可网页试播，`preserved` 明确未重新转存或重验。轮询失败使用独立 `pollError`，保留最后服务端状态；未知云写不得自动重试。网页媒体错误与剪贴板拒绝都有本地反馈。桌面选择/状态并列，1100px 以下状态紧随操作、先于候选列表。

当前使用无图表格片库与搜索结果，只有详情页按需加载单张海报；手机搜索输入独占一行。识别记忆结果使用可收缩的单列网格，长文件名与片名在按钮内完整换行，避免撑出页面。五组 11 路由、稳定 ID、同源 CSP 和 API 语义保留。精细指针桌面控件至少 36px（含 `a.button` 与表格行内 `<details>` 摘要），触屏与窄屏至少 44px；复选框通过完整标签提供点击区域。
