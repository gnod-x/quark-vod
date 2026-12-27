# Quark-VOD 影视工作台

<!-- impeccable:product-schema 1 -->

## Platform
web

## Users
管理自托管家庭影院的用户在电脑和手机上找片、选集、转存和播放。他们需要辨认同名作品，核对每次操作涉及的作品、季集和文件，了解任务进度，并在设置冲突或保护生效时知道下一步能做什么。

## Product Purpose
Quark-VOD 4.0.0 把影院点播、作品增强、维护预检、任务记录、空间保护和设置集中在同源 Web 页面。影院以选片和播放为主，管理页提供可核对的范围、风险提示、操作结果与恢复入口。

## Operating Context
- Python API 提供同源静态资源，独立 worker 消费共享任务队列。前端使用 Preact 和 TypeScript strict，由 Vite 8 构建。生产环境无需 Node 服务。
- 业务库使用 SQLite schema 4，独立的驱动运行状态使用 drive-runtime schema 2。两者的恢复条件见[迁移与回滚](docs/unified-migration.md)。人工单次执行不启用计划，`auto_sync` 已永久退役。
- 本机支持 8099 直连和 8091 Hub 的 `/services/vod` 入口。Jellyfin2 客户端负责正式播放、音轨字幕及观看状态。网页试播只接受保留当前代理前缀的同源 `/play` 地址，携带 `web=1` 时仅重定向到同源 `/media/{id}` 或 `/clean` 代理流，遵循 CSP `media-src 'self'`。

## Capabilities and Constraints

### 导航与点播
- `#cinema` 是独立的全宽影院主视图。首页展示精选作品和最近片目，片库、发现与作品搜索使用 2:3 海报和无图文字封面。详情只显示一套选季控件。切换作品、季集或版本时卸载旧试播。
- 管理区分 3 组，共 11 个管理路由。工作台包含 `#admin`、`#staging`、`#enhance`。任务与资源包含 `#automation`、`#transfers`、`#overview`、`#lifecycle`。接入与偏好包含 `#configuration`、`#sources`、`#notifications`、`#tools`。保留兼容别名与 `#tasks/<run-id>` 深链。
- 智能点播按实际阶段显示选源与提交结果。候选过期时重新检索，已保存的复用条目可直接点播。`ready` 表示入口读取核验通过，`preserved` 表示沿用旧入口且尚未重验。查询状态失败时保留原任务。影院详情可通过播放条返回当前任务，管理页通过顶栏「点播任务」恢复上下文并重新查询播放入口。

### 登录与退出
- 完成首次初始化后，WebUI 仅在 `POST /api/session/login` 时使用管理员令牌。提交即清空输入，连接成功后立即清除 JS 内存中的令牌副本。令牌不进入浏览器存储、Cookie、URL 或 DOM 属性。管理 API 继续兼容 `Authorization: Bearer` 请求。
- 登录签发独立的 HttpOnly、SameSite=Strict 签名会话 Cookie，HTTPS 下带 Secure。管理请求滑动续期，连续 30 天无管理操作后过期。Cookie 认证的写操作校验同源 Origin。直连路径为 `/`，挂载时使用应用的根路径，Hub 使用独立的 `qv_hub_session` 和 `Path=/services/vod`。
- 退出立即断开本页，服务端通过同源 `POST /api/session/logout` 吊销同次登录的全部续期副本，并按原路径清除 Cookie。只有服务端回执确认退出后才提示成功。未能保存或连接中断时，分别提示检查数据目录或再次确认。重连后旧响应不改变新会话。
- 吊销记录位于 `DATA_DIR/admin-session-revocations.json`，权限为 `0600`，只保存版本、全局截止时间及 nonce 摘要对应的到期时间。首次吊销前无需文件。写入时清理过期项，上限 512 条，超限时推进截止时间，较早签发的其他会话也可能需要重新登录。管理员可用 `revoke_all_sessions()` 拒绝截止秒之前签发的会话。
- 记录损坏、文件不安全或无法读取时拒绝 Cookie 认证。有效 Cookie 退出时若无法持久化吊销，仍清除浏览器 Cookie 并返回 HTTP 503 `session_store_unavailable`。此时无法保证其他副本已失效，应核查存储并按需轮换管理员令牌。恢复时应保留吊销记录，切勿通过删除文件解除故障。

### 配置与保护
- 28 项维护能力分别显示代码支持、依赖配置、当前开启和最近验证情况。作品和季集由服务端登记。先冻结只读预检，再确认执行。范围、参数或修订号变化或预检到期时，必须重新预检。
- 「到期与保护」按保护标记 ID 区分作品，取消时提交该 ID、分类和片名。旧列表缺少有效 ID 时按分类和片名请求。遇到同名歧义应刷新后逐条操作，受追更订阅保护时先取消对应季的追更。取消标记不会立即删除文件。
- 搜索节点保存携带快照 revision，服务端原子比较并更新（CAS）。冲突保留草稿，离开未保存的表单须确认。健康率只反映实际采样。本机 04:30 TVBox 维护默认通过 `--dry-run` 只读探测，结果写入维护日志，搜索配置和保鲜状态文件均保持原样。仅显式设置 `HOMETHEATER_SYNC_QUARK_SEARCH_WRITE=1` 才启用宿主同步写入。
- 通知凭据只写，配置 Cookie 提交即清空。遇到 429 时显示服务端提供的等待时间。

## Accessibility and Language
使用简体中文、可见键盘焦点、明确状态及恢复建议。默认深海午夜蓝和暖金强调，提供浅色主题。宽于 960px 时管理区显示 190px 左侧栏，960px 及以下改用抽屉。移动导航支持遮罩、Escape 和关闭回焦。控件默认至少 44px，只有宽于 730px 的精细指针模式可降至 36px，支持减少动态效果。

管理表格在窄屏转为分隔记录。详情、编辑与检查结果使用原生弹窗，720px 及以下显示为底部抽屉。关闭后保留本页草稿，隐藏字段校验失败时打开对应窗口。危险操作需展示对象、范围、后果和明确的确认动作。

## Evidence and Open Decisions
以上为工作台源码契约。视觉以 [DESIGN.md](DESIGN.md) 为准，接口与部署边界见[开发契约](CLAUDE.md)。合成回归、上线、真实云写、设备播放和通知送达分别验收，结果以[影院界面验收记录](docs/web-ui-acceptance.md)和对应发行记录为准。
