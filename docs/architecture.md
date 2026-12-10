# 系统架构说明

Quark-VOD 提供单工作进程（single ASGI worker）的 FastAPI 核心服务，负责网盘资源发现、片源转存与播放解析。当前完整执行驱动仍是夸克网盘；多网盘边界由 `drives.py` 的分享身份和能力注册表管理，识别链接不等于允许执行。可选的独立自动化 Worker 进程执行打包后的影院/片库与工作台维护任务，与 API 共享排队队列及最多两个并行执行槽；API 启动时不会自动拉起 Worker。搜索提供方可通过配置灵活替换与热重载；转存状态机由公共服务协调，账号与网盘 API 位于对应驱动；OpenList 当前作为远端存储与直链解析适配器。

```mermaid
flowchart LR
    Client[客户端 / 播放器] --> API[FastAPI 核心服务]
    API --> Search[搜索注册表快照]
    Search --> HTML[HTML 提供方]
    Search --> JSON[JSON 提供方]
    Search --> TG[Telegram 网页预览]
    Search --> PanSou[可选 PanSou 侧车]
    Search --> Trusted[白名单 Python 插件]
    API --> Resolve[播放协调器]
    Resolve --> State[SQLite 状态库]
    Resolve --> Registry[分享 / 持久网盘分发]
    Registry --> Transfer[公共 TransferService]
    Transfer --> Driver[Drive 协议]
    Driver --> Quark[QuarkDrive 夸克 API]
    Quark --> Store[RemoteStore 抽象]
    Store --> OpenList[OpenList 适配器]
    Resolve --> Ready[可读就绪校验]
    Ready --> OpenList
    Resolve --> STRM[已有 STRM 映射]
    STRM --> Jellyfin[可选 Jellyfin]
    Resolve --> Range[有界 MP4 Range 代理]
    Range --> OpenList
```

## 转存与存储边界

作品身份由共享 `source_identity` 结构化内核判断，不以搜索分数代替文件身份；多语别名组合、目录索引与明确状态供查包、后台审计、占位、保存、换源和恢复共用。私密 `source_bindings` 在主库之外保存经冻结确认的目录/精确文件映射，有界模型建议始终需要用户确认；接口、失效和持久协议见[资源身份解析](source-identity.md)。

搜索仅返回分享候选。转存前内核严格核对作品身份并挑选匹配文件；体积更大或文件名携带 `4K` 字样不能覆盖片名、年份、季号或集号冲突。作品锁、完整分享枚举策略、文件选择、持久保存意图与恢复位于共享 `TransferService`；底层 `Drive` 协议将账号、分享读取、提交/任务查询、目录和播放/删除交给适配器。夸克 API 实现已独立到 `QuarkDrive`；`QuarkTransfer` 保留兼容入口并使用同一公共状态机。普通点播、恢复、换源、播放、过期清理、自愈和强制重置按分享或持久 `pan_type` 分发；历史空类型按夸克，未知类型拒绝。当前真实执行驱动仍仅夸克，阿里云盘只识别，跨盘换源保持拒绝。分层、验证和未完成范围见[多网盘公共流程](multi-drive.md)。写入后端支持旧 Cookie 接口和夸克官方 Skill 使用的 OAuth/Open API：`QUARK_SAVE_BACKEND=auto`（默认）仅在显式配置 `QUARK_OFFICIAL_ACCESS_TOKEN` 时选官方接口，否则保留旧链路；`official` 模式缺少 OAuth token 会 Fail-Closed。两套凭据相互独立，Cookie 仍用于当前分享读取和写入后的目录核验。

官方 OAuth 浏览器流程由 `/api/admin/quark-official/oauth/*` 提供，并沿用管理 Bearer 鉴权。`page_code`、临时会话和授权码只留在 API 进程内；浏览器仅获取夸克授权页 URL、短期会话 ID 与状态。Access/refresh token、过期时间及 device ID 通过 `runtime-settings.json` 的原子 `0600` 写入保存，响应只提供是否已配置及来源。服务端在 access token 临近过期时用 refresh token 轮换并持久化新凭据；对于官方明确的 HTTP 400、`status=-1`、`errno=11001` 且无任务数据的前置鉴权拒绝，也会在服务端 OAuth 配置下串行强制续期并最多重试原请求一次。未配置续期凭据或续期后仍被拒绝会作为确定未受理错误清除本次 intent；其它未明确分类的 HTTP、网络和响应异常继续保留 intent。OAuth 不替换 Cookie。

未知拉丁字母译名的单集文件名，只有在通过季、集、年份与版本技术后缀核验后，才允许从同次枚举的父目录名称继承精确作品标识。通用压制组后缀可接受，但明确的剪辑/版本标签（如 `Director's Cut`、`Theatrical`、`Extended`、`Unrated` 以及冲突的编号 `Version/Part`）构成严格身份冲突；纯技术类 `Remastered` 或兼容分片标记不单独否定精确分集匹配。解析与挑文件共享确定性的 `episode_rules` 模块；日历日期不拆成集数，综艺期数与上/中/下分段按服务端 TMDB 分集或精确本地 NFO 映射，不能按经验或倍数公式猜测集数。文件带日期时必须一致，同日附加内容不继承正片身份；有限字形转换仍须证明完整作品、季号和精确文件，详见[综艺匹配边界](share-profile.md#综艺期数上下段与日期)。

发起不确定的远端云写前，服务端先持久化记录 `save_intent`（含目标槽位与夸克 `task_id`）。官方 Open API 的任务 ID 以 `official:` 前缀与旧 Cookie 任务区分；请求超时、HTTP 中断或进程重启，下次恢复会先核验已记录目标与任务状态，禁止盲目重新提交。重命名已转存文件前也会先保存稳定的夸克文件 `fid`，即使过程意外中断仍可精确找回文件。转存完成入库与到期清理队列入队处于同一个 SQLite 事务内。完成转存记录独立于播放就绪状态与 Jellyfin 激活状态；当某条记录仍有未决 `save_intent` 时，管理重置接口返回 HTTP `409` 并保留恢复状态，待原流程核验终态后才允许重置。

官方保存省略来自 Cookie 分享枚举的可选 `fid_token_list`，不混用两套 token。HTTP 错误默认仍为未知；仅 HTTP400 且结构化 `status=-1/errno=41020`、无任务数据的文件 token 校验拒绝可确认为未受理。提交、任务查询及目标核验阶段写入私密有界诊断，不保存原始响应或凭据。缺少任务 ID 且目标不存在时返回 `transfer_manual_review`。管理员明确接受重复风险后，可通过冻结核验启动独立恢复候选，保留旧 intent，沿用换源 journal、发布 receipt 和全部保护锁；不新增 schema、调度器或自动超时重提。详见[转存恢复](transfer-recovery.md)。

`RemoteStore` 保持最小接口集：`mkdir`、`direct_url`、`refresh_path_tree` 与 `remove`。创建和删除使用写挂载命名空间；直链获取与目录刷新使用播放挂载命名空间。建目录或删文件被拒会阻断当前生命周期；`refresh_path_tree` 仅为建议性刷新，不作为文件存在性证明。当前默认适配器封装 OpenList，但不将夸克分享解析与转存 API 混同为通用网盘协议。

播放解析按精确的「作品/季/集/版本（variant）」键合并并发请求。当需要触发新转存时，先按规范分类、标题、季号与版本获取共享工作锁，避免同一季内多个分集的目录写入或激活互相覆盖；对已保存且就绪片源的读取在获取写锁前即直接完成，不会被另一集的慢速转存阻塞。

## 状态协调与数据库边界

分享只读检查新增独立的 `share_profile.py`：优先队列递归扫描完整目录，以夸克原生尺寸、文件名及祖先目录生成分级画质证据，统一复用严格的全上下文身份选择器。影院搜索、批量检查、原始分享浏览、点播预览和审计共享这些证据；所有 `verified` 保持 false。完整树使用按分享/账号/季隔离的 128 项进程 LRU，私密画像持久化于单独的 `DATA_DIR/share_profile_cache.db`（0600、WAL、2000 项上限）。该库不属于主状态库迁移，schema 3 保持不变；临时网络错误只短暂冷却，截断不能证明缺失，转存和审计的严格枚举仍拒绝截断。纯缓存查询不访问网络或创建旁文件。token 边界、时限、证据与接口见[分享画像与递归验源](share-profile.md)。

同季偏好由 `season_preferences.py` 独立保存到 `DATA_DIR/season_preferences.json`（0600、跨进程锁、原子替换、最多 2000 项），按分类/片名年份/季/版本隔离，主库 schema 仍为 3。人工精确文件决定画质与目录轨道；跨源缺集降级不会覆盖仍有效的高清 auto 主源，人工/换源偏好也不被自动播放覆盖。历史审计和已完成转存可作为季锁兜底。严格匹配的已播集可补本地零空间 STRM/NFO 占位，云端只转存播放集，既有文件、单集保护和 save intent 协议保留；详见[同季锁源与零空间占位](season-consistency.md)。

SQLite 保存转存状态、保存意图恢复字段、STRM 映射、访问计数与清理队列。历史 `plays` 统计代表访问会话次数（亦暴露为 `playback_access_sessions`），不证明实际观影进度或播完。到期清理结合 Jellyfin 观看进度判定，绝不依据未完结的访问会话淘汰影片。每次播放解析都会刷新保留时间，但同一转存 30 分钟内的连续 Range 请求只记一次访问。自动预热、导入或播放标记不能覆盖用户显式置顶；写库失败向上传播，日志仅记录操作名与异常类型，不泄露片名或凭据。SQLite 启用 WAL 模式；跨进程文件锁置于 `VOD_DATA_DIR/locks`，可选媒体库根目录由 `VOD_CINEMA2_DIR` 独立控制。

`app/quark_vod/db.py` 通过 SQLite `PRAGMA user_version` 管理单调递增的 schema 版本：
- Schema 2 为已有数据库补充可空恢复字段 `save_file_fid`，不改动 schema 1 迁移 SQL。
- Schema 3（3.1 及之后版本）增加按版本（variant）隔离的转存、审计、STRM 映射、待上架/追更日历/通知/心愿单状态，以及 `replacement_commits` 换源凭证表。
- 旧版本数据库升级时在事务内先执行 `PRAGMA quick_check` 再迁移；任何校验失败即回滚并中止启动；版本高于当前代码支持值的数据库直接拒绝启动，绝不静默降级或自动重建丢弃数据。升级为单写者操作，切换版本前须先停止全部旧进程与宿主写者，并先保留经过校验的 SQLite 在线备份。

服务拓扑支持单进程、单 ASGI worker；进程内缓存、信号量与解析并发合并均按单进程设计。与服务共享同一数据目录的独立自动化 worker 或运维脚本必须通过 `VOD_DATA_DIR/locks` 中的跨进程锁协调，避免维护任务与播放或其它维护并行冲突。详情见[自动化架构](automation.md)与[统一影院架构](unified-cinema.md)。

## 安全换源

换源在独占维护租约及精确作品/版本锁下执行：先验证选中分享与文件身份、建立独立候选记录并持久化旧 STRM 快照与换源意图；在确认新源转存就绪、全部关联 STRM 激活成功并回读验证前，原有有效转存与审计继续作为权威版本；随后以单个 SQLite 事务提交切换、写入审计、封禁失效旧分享并记录唯一的 `replacement_commits` 凭证。提交前任何故障均回滚并恢复原 STRM 与保留旧文件；提交后仅当明确可确认旧文件不再被任何活跃映射引用时，才精确删除该旧文件。详情见[转存与多版本说明](transfer-evolution.md)。

## 播放模式

- **独立点播模式（关闭 Jellyfin）**：解析成功后直接返回已验证的可播放地址，不在磁盘生成或改写任何 STRM 文件。
- **Jellyfin 集成模式**：依赖已存在且身份匹配的 STRM 映射；STRM 内写入稳定的 `/play` 路由，播放时动态解析现役片源，而不固化短期签名链接。

MP4 播放可走 `/media` 有界 Range 代理：单次读取 2 MiB 块，进程内最多缓存 24 MiB（TTL 5 分钟），顺序多块流式播放时启用至多 3 块滑动窗口后台并发预读，最多允许 5 个并发上游读块（其中为前台实时读取/seek 保留 2 个槽位），`HEAD` 与单块小区间探测不触发预读。HTTP 层对 `/media` 与 `/clean` 共享最多 32 个并发流槽位，并在 `HEAD`、错误与客户端断开时即时归还；`/health` 异步响应，不受同步播放/转存线程拥塞影响。

## 搜索与运行时配置集成

搜索配置采用版本化 JSON：管理接口读取同时返回快照 fingerprint 作为 `revision`；WebUI 保存携带该 `revision` 在注册表 `RLock` 内执行 CAS 原子替换，冲突返回 `409`。旧客户端省略 `revision` 仍保持兼容，磁盘文档始终为 `{version,nodes}`。新部署可通过 `VOD_DEFAULT_PANSOU_URL` 在首次启动缺失配置文件时自动写入默认 PanSou 节点。每个搜索请求固定使用同一不可变快照；无效配置文件不会破坏当前内存中的上一有效快照。内置 Spider 以 `init/searchContent/detailContent` 为必需搜索生命周期，并提供可选首页、分类、播放候选、动作和本地搜索接口；仅选择仓库中白名单 Python 适配器，配置不携带代码，也不加载站点 Jar/脚本。独立 DSL 仅解析受限声明式规则，不执行站点代码。另允许管理员接入可信 Python 搜索插件（`quark_vod.search` + `VOD_SEARCH_PLUGINS` 白名单）。协议细节见[搜索插件与存储边界](plugins.md)。

在 WebUI「配置与集成」与 `/api/setup/admin-token`、`/api/admin/runtime-settings` 中提供了**首次部署向导与运行时配置热更新**（`app/quark_vod/runtime_settings.py`）：
- 未设管理员令牌时允许通过 `/api/setup/admin-token` 完成一次性初始化并写入 `0600` 文件 `DATA_DIR/admin-token`，之后永久锁定返回 `409`；若已在环境中配置令牌则跳过该向导。
- 核心连接（OpenList 地址/账号/密码、夸克读写挂载、对外播放基址）与可选影院设置（TMDB API Key、Jellyfin 启用/地址/API Key）均可在认证后通过 WebUI 原子保存至 `DATA_DIR/runtime-settings.json`（`0600`），并立即刷新内存配置、清理旧客户端缓存及更新 `strm_manager.PENDING_PREFIX`。TMDB 也支持宿主显式配置的 `TMDB_API_KEY[_FILE]` 或 `VOD_HOST_TMDB_XML`；WebUI 的配置状态复用 TMDB 请求的凭据解析器，只公开是否可用，不回显密钥。所有密码/Key 保持只写，公开视图绝不回显。

OpenList API 响应限制在 8 MiB 以内，并发鉴权失效共享单次串行 Token 刷新并禁用危险重定向；搜索缓存对完整非空结果保留 30 分钟，空/不完整结果保留 45 秒，并限频清理过期 `ps4_*.json` 临时缓存。

## 安全与受控维护

`/health` 与首次未初始化时的 `/api/setup/*` 面向初始化状态开放；全部 `/api/admin/*`、`/stats`、`/capability` 与 `/preheat` 强制 Bearer 鉴权。播放路线面向可信内网或受控网关，详见[安全边界](../SECURITY.md)。

破坏性维护默认禁用，启用同时要求启用 Jellyfin 保护核验，执行前获取互斥维护锁并核对 Jellyfin 会话、收藏、未完播、显式置顶、6 小时播放宽限期及未决 `save_intent`；无法确认即阻断。配额淘汰仅在严格校验证明目录下全部叶节点有效且无未决引用后，按最久未访问（从未访问且体积最大者优先）执行；`cleanup --enforce-quota` 默认不动到期队列，除非显式附加 `--with-expiry`。

## 通知设置

认证后的管理台「通知」页可将 Telegram Bot 凭据与观看提醒开关原子保存在共享数据目录的私密 `0600` 文件中；环境变量在首次网页保存前作为回退，一旦保存损坏即停止投递而非静默回退旧凭据。管理接口绝不回显 Bot token，测试消息带持久冷却限流，见[通知设置](notification-settings.md)。

## 容器与元数据边界

CLI 默认启动单进程 Uvicorn。公开容器默认以非 root UID `10001`、只读根文件系统、独立 `/data` 持久卷、32 MiB `/tmp` tmpfs、丢弃全部 Linux capabilities、`no-new-privileges`、256 MiB 内存与 128 进程上限运行，详见[安装、配置与运维](quickstart.md)。

孤立元数据与图片清理默认关闭：只有当 `JELLYFIN_METADATA_LIBRARY_DIR` 与 `JELLYFIN_METADATA_LIBRARY_PREFIX` 同时显式配置，且所有额外本地图片目录均在 `JELLYFIN_METADATA_EXTERNAL_ROOTS` 中声明为互不相交、真实解析不逃逸的普通文件路径后方可执行；遇到未知命名空间、权限错误或悬空逃逸符号链接一律 Fail-Closed 终止。

## 同源 WebUI V4（3.7.0）

`web/src/` 为唯一前端源码。Vite 8 构建 Preact/TypeScript strict 组件；5 组 11 页按组懒加载，旧命令式页面不再作为运行路径。共享 core 管理唯一 HTTP、会话 epoch、per-key 请求序列、AbortController 与格式化；Signals 管理内存会话、主题、路由、确认框、反馈和后台任务，页面使用统一 scope/dirty hooks。

V4 使用固定左侧栏与桌面吸顶栏、手机遮罩抽屉和浅深设计系统；影院作品/选集与真实四步进度组成主从双栏，任务与转存突出 KPI，搜索源、配置及增强维护以分节和折叠编辑组织。断点、可访问目标和具体视觉以 `DESIGN.md` 为准；生产仍不运行 Node。

`web/scripts/build.mjs` 对 Vite 中间产物拓扑排序，先重写依赖，再以最终文件字节 SHA-256 前 12 位命名。当前生成 10 个资源（9 JS、1 CSS），构建限定 8–12，API/Hub 白名单上限仍为 32。静态及反引号动态 import 都必须闭合到 manifest；`--check` 无写入逐字节核对，不接受未 hash 原资源名。HTML 只使用相对 `admin-assets/`，保留静态版本锚点，拒绝内联脚本和样式。Node 仅为构建/测试依赖，运行态仍是 Python 静态响应。

管理接口统一 Bearer；token 仅存页面内存，连接提交即清空，不写 URL、Cookie、浏览器存储或 DOM 属性。退出/重连中止旧请求，旧 401 不影响新会话。原有路由、兼容别名和任务深链保留，前进/后退比较完整 tab/runId。dirty 路由守卫使用原生 Dialog，支持取消/Escape/焦点回退。

影院分片库与作品详情；选作品/季集/版本清理旧片源和播放器，海报缺失或失败使用确定性深色文字封面。未完成任务跨页恢复完整作品与任务上下文，登出后不恢复旧会话任务；试播只允许同源 `/play` 并保留反代 BASE。任务中心记录独立显示只读 `operation_title` 和安全 `scope_summary`，有活动任务且页面可见时轻量轮询；这两个字段不写回运行存储，不包含路径或 URL。

能力目录保留四维真实状态，并显式返回 `domain` 与 `scope_mode`，前端不靠正则猜测。维护只接受服务端登记作品或全局 scope；范围/参数变化作废预检，执行仍提交冻结 `preview_id`、revision、幂等 key，复用原共享 worker 队列。外部库只读 WAL-aware 访问、原 library/work 锁、观看/收藏保护、原子元数据写入和未知 intent 阻断均保留；没有任意命令/路径/URL 执行器或直接 Jellyfin SQL writer。

集成、任务、通知和识别记忆保持独立 revision。Sources 的 revision 为 snapshot fingerprint：GET 返回、V2 PUT 提交，在注册表 RLock 内比较并原子替换；409 保留编辑输入。旧省略 revision 的调用仍兼容，磁盘配置仍 `{version,nodes}`。该 CAS 不改变媒体锁、队列或 SQLite schema。通知 token 只写，成功保存清空新输入；测试 429 保留 Retry-After，不自动重试。

工作台设置与识别记忆文件独立于 SQLite schema，schema 保持 3；记忆编辑只影响未来识别。`auto_sync` 永久退役，人工单次运行不启用计划。实现细节见[前端开发](../web/README.md)、[统一职责](unified-cinema.md)、[能力覆盖](workbench-coverage.md)、[维护操作](workbench-operations.md)和[偏好](workbench-preferences.md)。隔离、发行包、容器、实际代理和设备播放各自验证，不能以 UI 或 fixture 成功推断部署完成。

## 现代影音列表与无框工作台

当前开发版经用户授权将片库、发现与作品搜索升级为现代海报网格，候选源与包内文件保留分隔列表；TMDB 图片懒加载，无图/失败使用确定性深色文字封面，详情只显示一套选季。五组 11 路由、稳定 ID、同源 CSP 和 API 语义保留。精细指针桌面控件至少 36px（含 `a.button`），触屏与窄屏至少 44px；复选框通过完整标签提供点击区域。
