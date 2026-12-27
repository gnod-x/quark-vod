# 系统架构说明

Quark-VOD 由单 ASGI worker 的 FastAPI 核心服务、可选独立自动化 worker、共享 SQLite/私密数据目录及同源 WebUI 组成。网盘执行复用一套 `TransferService`，底层包含夸克及阿里云盘、115、天翼、百度四个新增原生协议适配器。新增网盘默认关闭，按真实账号、原生目录和 OpenList 映射配置后显式启用；账号与真实云写/播放仍须独立验收。

API 负责发现、点播协调、状态与播放入口；独立 worker 执行包内影院和维护任务，共享原队列与最多两个执行槽，不由 API 隐式启动。OpenList 提供同账号挂载映射和直链，不能代替各网盘的分享授权、精确保存和任务协议。

```mermaid
flowchart LR
    Client[客户端 / 播放器] --> API[FastAPI 单 ASGI worker]
    API --> Search[搜索注册表 / 启用网盘候选]
    API --> Resolve[播放 / 换源 / 恢复协调]
    Resolve --> State[SQLite schema 4]
    Resolve --> Registry[分享或持久 pan_type 分发]
    Registry --> Admission[共享接单状态 / 每盘租约]
    Admission --> Transfer[唯一 TransferService]
    Plugins[管理员本机驱动安装包] --> Admission
    Transfer --> Confirm[SaveConfirmation / 提交与接续]
    Confirm --> Owners[私密 owner / 账号、父目录与目标对象]
    Confirm --> State
    Transfer --> Driver[Drive / DrivePaths]
    Driver --> Quark[QuarkDrive]
    Driver --> Native[Alipan / P115 / Cloud189 / Baidu]
    Driver --> External[受信任外部 MountedDrive]
    Native --> HTTP[共享受限 HTTP 与原生目录操作]
    Quark --> OpenList[OpenList 同账号读写挂载]
    Native --> OpenList
    Resolve --> Ready[读取就绪 / 有界 Range]
    Ready --> OpenList
    Resolve --> STRM[可选 STRM 映射]
    Worker[独立追更 worker] --> Library[影院入库与通知]
    API --> Library
    Library --> STRM
    Library --> Jellyfin[可选 Jellyfin]
    Jellyfin --> STRM
    Settings[私密 CAS 配置 / 默认禁用] --> Registry
```

## 搜源和分集核验

`search.query_order` 负责查询顺序，`source_selection.ScanPosition` 负责对去重后的候选分批。播放、入库、追更与审计继续共享文件身份判断。追更通过 `season_queue.defer_source` 在原日历行原子保存两项位置提示，沿用 schema 4。设置修订和搜索节点配置不随重试变化。

每轮重新验证网盘可用性与目标文件。旧位置不会授予保存权限，首批结果不能代表全部候选。完整性条件与队列边界见[自动化](automation.md)和[分集身份](source-identity.md)。

## 媒体库通知与收录

日更沿用独立 worker 的持久队列。同日中断后，worker 可在原计划窗口内补排一次，日更从私密阶段报告复用已确认的工作。每轮都重新核对保护数据、执行 Jellyfin 刷新并确认扫描结果。待上架按到期数量和剩余预算取数，优先作品与最早到期作品交替检查。规则见[同日续跑](automation.md#同日续跑)与[待上架批量与顺序](automation.md#待上架批量与顺序)。

手动入库与追更共享 `cinema.library.notify_library`。剧集通知要求作品目录、STRM、剧集 NFO 与目标 TMDB 编号吻合。Jellyfin 按规范片名返回候选，调用方再核对映射目录、媒体类型和提供者编号。返回集有截断、同目录身份冲突或多个精确匹配时停止通知。

已收录和首次加入的剧集都向 `/Library/Media/Updated` 提交该剧单一目录的 `Created` 事件。已定位的电影可以刷新对应条目。追更将通知和预热的待办分别保存在日历。通知成功代表媒体库已接受请求，异步收录的验收还要核对非虚拟分集的实际路径、剧集归属、季号和集号。详见[追更与刷新](automation.md)。

对于已经收录且缺图的分集，`episode_artwork.py` 核对 Jellyfin 只读索引、本地映射和分集资料。下载后只创建缺失的剧照，逐集通知 Jellyfin 验证本地图片。追更复用分季表，日更按季补齐历史缺图。独立重试记录不参与转存或预热。详见[分集剧照补全](automation.md#分集剧照补全)。

## 转存与存储边界

作品身份由共享 `source_identity` 结构化内核判断，不以搜索分数代替文件身份；`source_selection` 统一候选分数、TMDB 与 NFO 上下文合并、同季来源提示、精确分集选择和不完整扫描结果。手动点播、首次上架、片源核验与追更复用这些能力，各自保留是否发布、确认或转存的业务策略。季集匹配依赖 exact episode table，未创建 NFO 的作品也可使用同一分集证据。私密 `source_bindings` 在主库之外保存经冻结确认的目录/精确文件映射，有界模型建议始终需要用户确认；接口、失效和持久协议见[资源身份解析](source-identity.md)。

搜索只返回候选，不启动云写。`source_identity` 严格核对作品、年份、季集和版本，画质/大小不能覆盖身份冲突。`TransferService` 负责作品锁、完整枚举、选片与恢复分发，保存确认交给 `transfer_confirmation.SaveConfirmation`。`Drive` 把账号核验、分享 session、提交/任务查询、原生目录和精确文件操作交给适配器。五盘及受信任插件均由注册表组合为 `TransferService(drive)`。业务入口与原生操作通过 `service.drive` 显式分开。新任务按分享，已保存播放、恢复、清理、自愈和重置按持久 `pan_type` 分发；历史空类型仅兼容夸克，未知或未启用网盘拒绝。跨盘换源仍拒绝，夸克专用配额扫描/治理和外挂字幕等未因此变成通用能力。分层与接入见[多网盘公共流程](multi-drive.md)。

夸克写入后端保留旧 Cookie 接口和官方 Skill 使用的 OAuth/Open API：`QUARK_SAVE_BACKEND=auto`（默认）仅在显式配置 `QUARK_OFFICIAL_ACCESS_TOKEN` 时选官方接口，否则保留旧链路；`official` 模式缺少 OAuth token 会 Fail-Closed。两套凭据相互独立，Cookie 仍用于当前分享读取和写入后的目录核验。

Cookie 控制请求限定 `https://drive.quark.cn:443` 并拒绝所有重定向。原生和分享目录的分页总数
读取响应顶层 `metadata._total`，兼容 `data` 内的 `_total/total`；所有已提供总数必须合法且一致。
目录仍须稳定分页、唯一名称/FID、有效类型与尺寸；缺少总数或异常响应不能证明对象缺失。
显式主账号/侦察账号来源的摘要绑定滚动 Cookie，替换或清除来源会作废旧 token 和目录缓存，
拒绝迟到旧响应。可选私密 Cookie state 文件升级为 schema 2；无来源绑定的旧平面状态不恢复登录，
SQLite 与 drive-runtime schema 不变。

官方 OAuth 浏览器流程由 `/api/admin/quark-official/oauth/*` 提供，并沿用管理 Bearer 鉴权。`page_code`、临时会话和授权码只留在 API 进程内；浏览器仅获取夸克授权页 URL、短期会话 ID 与状态。Access/refresh token、过期时间及 device ID 通过 `runtime-settings.json` 的原子 `0600` 写入保存，响应只提供是否已配置及来源。服务端在 access token 临近过期时用 refresh token 轮换并持久化新凭据；对于官方明确的 HTTP 400、`status=-1`、`errno=11001` 且无任务数据的前置鉴权拒绝，也会在服务端 OAuth 配置下串行强制续期并最多重试原请求一次。未配置续期凭据或续期后仍被拒绝会作为确定未受理错误清除本次 intent；其它未明确分类的 HTTP、网络和响应异常继续保留 intent。后台定时续期及 11001 强制续期在落盘时核对原 access/refresh/device 快照，跨进程或新授权导致快照变化时保留已提交凭据，清除登录不能被迟到续期恢复。OAuth 不替换 Cookie。单账号只保留最近开始的一次浏览器授权，新 start 在联网前推进代次并废弃旧会话；迟到的旧 start 不能重新登记，旧 poll 即使未收到显式 cancel 也不能覆盖新凭据。单会话最多一个在途 poll；网络交换结束后，取消、过期检查与凭据提交使用同一会话锁。交换或保存失败会丢弃会话，须重新开始授权，不留下永久 checking。

未知拉丁字母译名的单集文件名，只有在通过季、集、年份与版本技术后缀核验后，才允许从同次枚举的父目录名称继承精确作品标识。通用压制组后缀可接受，但明确的剪辑/版本标签（如 `Director's Cut`、`Theatrical`、`Extended`、`Unrated` 以及冲突的编号 `Version/Part`）构成严格身份冲突；纯技术类 `Remastered` 或兼容分片标记不单独否定精确分集匹配。解析与挑文件共享确定性的 `episode_rules` 模块；日历日期不拆成集数，综艺期数与上/中/下分段按服务端 TMDB 分集或精确本地 NFO 映射，不能按经验或倍数公式猜测集数。文件带日期时必须一致，同日附加内容不继承正片身份；有限字形转换仍须证明完整作品、季号和精确文件，详见[综艺匹配边界](share-profile.md#综艺期数上下段与日期)。

首次保存、普通接续、换源与隔离恢复使用同一确认流程。新提交先持久化父目录摘要、精确目标与 `save_intent`，收到有效任务 ID 后再记录。各盘保存前复核原父目录内的精确文件身份，只提交一个文件；分页不完整、鉴权/网络错误及未知返回都不能作为目标缺失或未受理的证明。115 分享接收没有任务查询协议，结果未知只核验原目标；百度缺任务 ID 时同样不重发，天翼完成状态缺明确失败计数仍保持 unknown。官方 Open API 的任务 ID 以 `official:` 前缀与旧 Cookie 任务区分；请求超时、HTTP 中断或进程重启，下次恢复会先核验已记录目标与任务状态，禁止盲目重新提交。重命名已转存文件前也会先保存所属网盘的稳定文件 `fid`，即使过程意外中断仍可精确找回文件。转存完成入库与到期清理队列入队处于同一个 SQLite 事务内。完成转存记录独立于播放就绪状态与 Jellyfin 激活状态；当某条记录仍有未决 `save_intent` 时，管理重置接口返回 HTTP `409` 并保留恢复状态，待原流程核验终态后才允许重置。

官方保存省略来自 Cookie 分享枚举的可选 `fid_token_list`，不混用两套 token。HTTP 错误默认仍为未知；仅 HTTP400 且结构化 `status=-1/errno=41020`、无任务数据的文件 token 校验拒绝可确认为未受理。提交、任务查询及目标核验阶段写入私密有界诊断，不保存原始响应或凭据。缺少任务 ID 且目标不存在时返回 `transfer_manual_review`。管理员明确接受重复风险后，可通过冻结核验启动独立恢复候选，保留旧 intent，沿用换源 journal、发布 receipt 和全部保护锁；不新增 schema、调度器或自动超时重提。详见[转存恢复](transfer-recovery.md)。

`DrivePaths` 统一每盘的写挂载、播放挂载与点播根目录。原生授权和 OpenList 必须是同一真实账号，原生根目录 ID 与读写完整路径须指向同一目录；百度根标识使用网盘内规范绝对路径。启用网盘的点播根路径不可相同或互相包含；百度保存目标还须是经 `folder_id` 回映射核实的直接 `vod_…` 子槽位。只读账号/原生目录检测不证明 OpenList 挂载正确。

`MountedDrive` 共享受限 HTTP、路径映射和精确目录操作；各新增驱动原生创建、枚举、重命名/删除自己的文件，再由 OpenList 提供播放直链与建议性刷新。`QuarkDrive` 直接使用注入的 OpenList 客户端执行 `mkdir/direct_url/refresh_path_tree/remove`，创建和删除都须明确返回 `True`。任何建目录/删文件失败都阻断生命周期；刷新不是存在性证明。内建驱动 HTTP 使用源码限定的 HTTPS 主机，外部驱动的主机声明须与审阅后的 manifest 一致；公共 HTTP 禁止重定向和自动重发云写，可信插件本身仍不是沙箱。

旧转存记录省略年份时，只有现有唯一 STRM 映射能将其恢复到规范作品；最终完成校验使用同一规范标题，同时精确核对分类、季集、版本和远端路径，不放宽 owner 或驱动代次。

非标准后缀大文件的格式探测只信任精确的 `206 bytes 0-63/<持久对象大小>`、64 字节未压缩响应；HTTP 200、HTML/JSON/XML、错误长度与范围均为未知。只有少量明确的非视频签名才进入终态拒绝，未知格式保留文件和 intent；Ogg/ID3 不能据此认定非视频。详见[转存恢复](transfer-recovery.md)。

`server.py` 协调播放和预热。`playback_jobs.py` 按精确 Work 键合并未完成的 Future，等待超时后保留在途任务。`playback_candidates.py` 最多并行预览三个未检查分享，最终候选由 `TransferService` 重新验源。`playback_ready.py` 仅缓存成功结果。等待结果和命中缓存都通过 `_current_result` 在片库共享租约下重新查询已发布的转存 ID、路径和网盘，再在驱动租约下检查 owner、驱动指纹和媒体版本。旧结果不得直接复用。已就绪片源可在获取季锁前读取。

`POST /preheat` 在预约任务前核对坐标。显式 `s=0,e=0` 或电影分类的零坐标只匹配 `strm_map` 中该版本的电影。显式 `s=0,e>0` 表示特典。明确给出分类和完整剧集坐标时直接采用该集，缺分类时在相同坐标中求唯一分类。只传集号时只查正季。省略季集且未限定为电影时，匹配结果按分类、规范片名及电影或剧集分组。只有一组时选电影或最早的匹配分集。缺少匹配、同名跨分类或电影与剧集并存时返回 HTTP 400，不预约预热。

Resolver、TransferService、恢复、换源及入库发布统一用 `coordination.work_lock_name(cat,title,season,variant)`，不混用三、四、五元组。锁顺序为 library → work → 单个 STRM；嵌套同名锁可重入。pending 的读取、身份核验、比较和替换共用短时 STRM 锁，所有原子 STRM 写入也持此锁。因此已保存播放可绕过慢速季锁，并与发布占位的检查/写入互斥；原子替换本身不被当作并发覆盖保护。

Readiness 和日更 canary 共用 `media_probe.py`：只请求 0–63 字节及 identity 编码，最多读取 65 字节。必须是精确 206/Content-Range、有效总大小、正确响应长度，已知持久文件大小还须一致。HTML/JSON/XML、文本错误体、压缩响应及范围未知均不能记为可读；未知不会授权文件删除。成功只证明可信短读，不证明整片解码或设备播放。

## 网盘驱动的发现与接单门禁

`drive_plugin_bundle.py` 从管理员维护的本机目录发现单文件驱动安装包（`manifest.json` + `adapter.py`），扫描只校验格式、语法、文件身份和摘要。显式加载后，可信 Python 类继承 `MountedDrive`、使用 `api_version=1` 并交给同一 `TransferService`；无 Web 上传、远程 pip 或依赖下载入口，代码以服务进程权限执行。搜索提供方继续只返回候选，不能充当网盘协议。

`drive_plugins.py` 在 `DATA_DIR/drive-runtime/plugins.json` 持久保存接单状态与不可变 generation（文件 schema 2、0600），通过跨进程控制锁与每盘 `flock` 保护 `active/draining/unloaded`。drain 停止新操作，已持有租约的调用继续；卸载前须空闲，resume 可取消 draining。load 创建新 generation，旧实例不能取得新资格。busy 是持锁网盘调用的即时状态，不代表物理播放连接数或全部云端任务。

内建五盘也使用这套门禁，初始 active；四个新增原生账号的默认 disabled 和外部账号的显式 enabled 与驱动接单状态分别管理。`GET /api/admin/drive-plugins` 只读发现；带 revision 的 PUT 负责 load/drain/unload/resume，外部加载同时核对候选 bundle/digest，冲突不自动重提。接口统一 Bearer，UI 复用 Dialog、scope、dirty 与 CAS 保护。

API/Worker 共享插件目录、运行状态、账号配置与 owner 树；`VOD_DRIVE_PLUGIN_DIR[_FILE]` 指定插件目录，默认 `BASE_DIR/drive-plugins`。每个进程按已登记摘要导入代码，扫描不执行；卸载通过门禁阻止旧引用继续调用，不强杀在途操作。详细格式、更新与恢复流程见[网盘驱动插件](drive-plugins.md)。

`LeasedOperations` 让服务和适配器的公开方法在调用时核验同一代次，预先取得的方法也受控。`media_api.py` 对 `/media` 及绑定 `transfer_id` 的 `/clean` 重新获取片库和驱动租约，覆盖当前记录、owner、代次及媒体版本检查和首个上游响应的打开。绑定的 `/clean` 必须精确匹配播放挂载 URL。旧独立链接仍校验来源，卸载不撤回已打开的主机流和服务外直链。

## 原生任务的持久账号归属

`drive_owners.py` 在 `DATA_DIR/drive-owners/<STATE_DB绝对路径摘要>/<transfer-id>.json` 私密保存网盘、账号、根目录和读写映射。夸克同时绑定 OpenList 服务，其他原生盘绑定内部盘及根 ID，外部驱动还绑定实现摘要。新版本不能自动接管旧任务。重新加载原摘要后仍须核对原账号和目录。

新提交写入 `destination`（规范父路径与原生目录 ID 的 SHA-256），目标回读后写入 `object`（目标 FID、大小、写路径摘要）。旧 owner 按已有证据读取。历史夸克无绑定仍允许兼容读取，不能删除。无历史目标 FID 的已完成记录仅允许管理员通过[冻结摘要认领](transfer-recovery.md#夸克历史归属核查)补齐归属。其他盘已有远端对象或未决意图时缺少绑定即停止。归属冲突不能通过改配置、补认领或删除 owner 解除。详见[夸克对象归属与清理](transfer-recovery.md#夸克对象归属与清理)。

备份要保持状态库绝对路径关系，同步保留 WAL 一致快照、完整 owner 和运行树、初始化标记、原插件、私密设置及凭据来源、STRM/NFO。按原状保留 `drive-settings.json` 的存在或缺失状态。

## 状态协调与数据库边界

[影院片库与追更](unified-cinema.md#影院片库与追更)复用 SQLite 现有表。片库按 `strm_map` 分组，从同一只读快照查询完成的转存。关闭快照后按需读取作品 NFO，进程只缓存文件元数据。订阅在同一事务写日历及作品置顶，取消以 `BEGIN IMMEDIATE` 核对季身份、递增修订并检查其他在看季。无需新表、常驻索引进程或新增定时任务。

分享目录和画质证据由 `share_profile.py` 生成。影院搜索、原始分享浏览、预览、审计与保存共用身份核验。画质证据均标为 `verified=false`。完整树进入 128 项进程缓存。私密画像库为独立的 `DATA_DIR/share_profile_cache.db`，最多 2000 项。缓存查询不触网，读连接能够看见已提交的 WAL。数据库不存在时不创建，存在时 SQLite 可能建立私有旁文件。处理截断、限流和驱动切换的规则见[分享画像与递归验源](share-profile.md)。

同季偏好由 `season_preferences.py` 独立保存到 `DATA_DIR/season_preferences.json`（0600、跨进程锁、原子替换、最多 2000 项），按分类/片名年份/季/版本隔离，主库 schema 为 4。人工精确文件决定画质与目录轨道；跨源缺集降级不会覆盖仍有效的高清 auto 主源，人工/换源偏好也不被自动播放覆盖。历史审计和已完成转存可作为季锁兜底。严格匹配的已播集可补本地零空间 STRM/NFO 占位，云端只转存播放集，既有文件、单集保护和 save intent 协议保留；详见[同季锁源与零空间占位](season-consistency.md)。

SQLite schema 4 保存转存状态、保存意图恢复字段、STRM 映射、访问计数、有效清理队列，以及规范化的追更尝试/退避/交付状态。历史 `plays` 统计代表访问会话次数（亦暴露为 `playback_access_sessions`），不证明实际观影进度或播完。到期清理结合 Jellyfin 观看进度判定，绝不依据未完结的访问会话淘汰影片。每次播放解析都会刷新保留时间，但同一转存 30 分钟内的连续 Range 请求只记一次访问。自动预热、导入或播放标记不能覆盖用户显式置顶；写库失败向上传播，日志仅记录操作名与异常类型，不泄露片名或凭据。SQLite 启用 WAL 模式；跨进程文件锁置于 `VOD_DATA_DIR/locks`，可选媒体库根目录由 `VOD_CINEMA2_DIR` 独立控制。

`db.py` 管理连接和业务事务，`state_schema.py` 按 `PRAGMA user_version` 逐级迁移并验证结构。

- Schema 2 为已有数据库补充可空恢复字段 `save_file_fid`，不改动 schema 1 迁移 SQL。
- Schema 3（3.1 及之后版本）增加按版本（variant）隔离的转存、审计、STRM 映射、待上架/追更日历/通知/心愿单状态，以及 `replacement_commits` 换源凭证表。Schema 4 将追更重试与交付标记规范化为受约束列，并为有效清理任务加入每转存唯一约束。
- 旧版本数据库升级时在事务内先执行 `PRAGMA quick_check` 再迁移；任何校验失败即回滚并中止启动；版本高于当前代码支持值的数据库直接拒绝启动，绝不静默降级或自动重建丢弃数据。升级为单写者操作，切换版本前须先停止全部旧进程与宿主写者，并先保留经过校验的 SQLite 在线备份。

服务拓扑支持单进程、单 ASGI worker；进程内缓存、信号量与解析并发合并均按单进程设计。与服务共享同一数据目录的独立自动化 worker 或运维脚本必须通过 `VOD_DATA_DIR/locks` 中的跨进程锁协调，避免维护任务与播放或其它维护并行冲突。详情见[自动化架构](automation.md)与[统一影院架构](unified-cinema.md)。

## 安全换源

换源在独占维护租约及精确作品/版本锁下执行：先验证选中分享与文件身份、建立独立候选记录并持久化旧 STRM 快照与换源意图；在确认新源转存就绪、全部关联 STRM 激活成功并回读验证前，原有有效转存与审计继续作为权威版本；随后以单个 SQLite 事务提交切换、写入审计、封禁失效旧分享并记录唯一的 `replacement_commits` 凭证。提交前任何故障均回滚并恢复原 STRM 与保留旧文件；提交后仅当明确可确认旧文件不再被任何活跃映射引用时，才精确删除该旧文件。详情见[转存与多版本说明](transfer-evolution.md)。

## 播放模式

- **独立点播模式（关闭 Jellyfin）**：解析成功后直接返回已验证的可播放地址，不在磁盘生成或改写任何 STRM 文件。
- **Jellyfin 集成模式**：依赖已存在且身份匹配的 STRM 映射；STRM 内写入稳定的 `/play` 路由，播放时动态解析现役片源，而不固化短期签名链接。

MP4、M4V、MOV、MP41 走版本化 `/media/{id}`。默认保留 MKV 的原播放路径。OpenList 挂载支持精确字节范围时，可通过进程环境 `VOD_MKV_RANGE_CACHE=1` 让 MKV 也走分块代理。已绑定转存 ID、版本及播放路径的旧 MKV `/clean` 链接在启用时共享分块，限跳过 0 或 8 字节。独立清洗链接仍走原流式读取。网页试播始终使用同源路径。

每块 2 MiB，进程缓存上限 24 MiB，有效期 5 分钟。已知文件大小时，以扣除前导字节后的长度直接定位后缀范围。首块和后续块都核对净长度，后台读取也在进入缓存前核验。首块冲突返回 502，正常越界返回 416，中途发现长度变化立即终止。相同的代次、对象、地址、偏移与块号共用一次加载。五个上游读取槽中至少两个留给前台，最多同时预读三块。开放末端的 Range 需先消费 512 KiB 或当前块的剩余部分。HEAD 和单块请求不预读。两个路由共用 32 个 HTTP 流槽，断开、异常和 HEAD 都会归还。

Readiness 的同一绝对 deadline 传到客户端锁等待、OpenList 登录、刷新、分页、Quark 请求和短读；
到期不再发探针，也不另开无界后台刷新。媒体版本加入 OpenList 端点、账号与映射的摘要，
不因无关运行设置 revision 变化而失效。块与预取键另含 URL 和缓存 epoch；配置重置清空缓存，
上游读取完成后在同一把锁内复核 epoch。代次已变化时返回 409，不向等待读取的请求或缓存发布旧块。旧流不得跨 epoch 获取后续块。摘要不回显凭据。

管理重置在维护及作品锁下核对置顶、近期访问与集成模式的观看/收藏保护，未知即停止。
历史记录不改写后继的共用入口；来源审计只在分享身份相符时清除。
强制重置和换源回收复用精确叶文件核验，在入口处理前后检查名字、类型、持久大小，
有持久目标 FID 的未决行还须匹配该 FID；目录或变化对象不删除。
夸克已完成历史行没有持久账号绑定和目标 FID 时停止删除。
OpenList 按名称删除，无法跨系统原子比较并删除。`OpenListClient.remove` 设置 `retry=False`，鉴权失败不会触发重登重放。

## 搜索与运行时配置集成

搜索配置采用版本化 JSON：管理接口读取同时返回快照 fingerprint 作为 `revision`；WebUI 保存携带该 `revision`，在进程内 `RLock` 和配置旁 `search.json.lock` 的跨进程 `flock` 内重读、执行 CAS 与原子替换，冲突返回 `409`。旧客户端省略 `revision` 仍保持兼容，磁盘文档始终为 `{version,nodes}`。新部署可通过 `VOD_DEFAULT_PANSOU_URL` 在首次启动缺失配置文件时自动写入默认 PanSou 节点。每个搜索请求固定使用同一不可变快照；无效配置文件不会破坏当前内存中的上一有效快照。内置 Spider 以 `init/searchContent/detailContent` 为必需搜索生命周期，并提供可选首页、分类、播放候选、动作和本地搜索接口；仅选择仓库中白名单 Python 适配器，配置不携带代码，也不加载站点 Jar/脚本。独立 DSL 仅解析受限声明式规则，不执行站点代码。另允许管理员接入可信 Python 搜索插件（`quark_vod.search` + `VOD_SEARCH_PLUGINS` 白名单）。协议细节见[搜索插件与存储边界](plugins.md)。

在 WebUI「配置与集成」与 `/api/setup/admin-token`、`/api/admin/runtime-settings` 中提供了**首次部署向导与运行时配置热更新**（`apps/server/src/quark_vod/infrastructure/config/runtime_settings.py`）：
- 未设管理员令牌时允许通过 `/api/setup/admin-token` 完成一次性初始化并写入 `0600` 文件 `DATA_DIR/admin-token`，之后永久锁定返回 `409`；首启只接受 16–256 个可见 ASCII 字符（0x21–0x7e），前后端一致，非法输入不会写文件或锁住向导。已有环境令牌保留原长度兼容；若已在环境中配置令牌则跳过该向导。
- 核心连接（OpenList 地址/账号/密码、夸克读写挂载、对外播放基址）与可选影院设置（TMDB API Key、Jellyfin 启用/地址/API Key）均可在认证后通过 WebUI 原子保存至 `DATA_DIR/runtime-settings.json`（`0600`），并立即刷新内存配置、清理旧客户端缓存及更新 `strm_manager.PENDING_PREFIX`。TMDB 也支持宿主显式配置的 `TMDB_API_KEY[_FILE]` 或 `VOD_HOST_TMDB_XML`；WebUI 的配置状态复用 TMDB 请求的凭据解析器，只公开是否可用，不回显密钥。所有密码/Key 保持只写，公开视图绝不回显。


四个新增网盘由独立 `drive_settings.py` 管理，通过「配置与集成 → 其他网盘」及 `/api/admin/drives` 的 GET、带 revision 的单盘 PUT 和只读 test 配置。`DATA_DIR/drive-settings.json` 使用 schema 1、0600、跨进程锁与原子 CAS，冲突返回 409，凭据只写、留空保留、移除需显式声明；损坏/权限异常停止执行。每盘当前一个账号，默认 disabled；字符串字段支持 `VOD_DRIVE_<ID>_<FIELD>[_FILE]`，保存值优先于环境回退，API 和 worker 共享配置。

阿里使用消费级原生 refresh token 和设备签名，不混用 Open OAuth。真实账号核验后，只有私密配置仍保存同一旧 refresh token 时才 CAS 写入轮换值，不增加公开 revision、不覆盖管理员新值；存活进程可接续同一稳定配置的轮换值。环境或外部 `_FILE` 只读来源不会自动写回或创建私密配置，运维须更新来源并协调重启；上游多进程同时换旧 token 的许可不能由本地 CAS 保证。115 自有文件使用官方 Open API，分享使用同账号网页 Cookie；天翼和百度使用显式网页 Cookie。协议和授权限制见各 [provider 文档](multi-drive.md#当前适配范围)。

OpenList API 响应限制在 8 MiB 以内，并发鉴权失效共享单次串行 Token 刷新并禁用危险重定向；搜索缓存对完整非空结果保留 30 分钟，空/不完整结果保留 45 秒，并限频清理过期 `ps4_*.json` 临时缓存。

AI、Jellyfin 与带管理 Bearer 的内部 API 客户端统一通过 `api_http.urlopen` 发出请求，连接检测也使用此入口。所有 30x 均拒绝，不转发凭据、不改写 POST 为 GET；反代须直接配置最终 API 地址。连接检测仅接受有界 JSON 对象及必需的 Jellyfin Id/Version、非空模型 id 列表，错误页或空模型列表不记可用。媒体下载继续使用其独立的受限下载协议。

## 安全与受控维护

`/health` 和首次初始化的 `/api/setup/*` 可用于查看启动状态与完成配置。`/api/admin/*`、`/stats`、`/capability` 和 `/preheat` 需要管理授权。浏览器登录、服务端吊销、Cookie 作用域和来源检查见[安全说明](../SECURITY.md)。

破坏性维护默认禁用，启用同时要求启用 Jellyfin 保护核验，执行前获取互斥维护锁并核对 Jellyfin 会话、收藏、未完播、显式置顶、6 小时播放宽限期及未决 `save_intent`；无法确认即阻断。OpenList 完整目录响应须包含有效 `total/content`，总数一致、名字唯一、字段有效且不超过 10,000 条；损坏或截断不当作空目录。配额统计完整递归至多 4 层/10,000 项，按最久未访问顺序只淘汰精确 done 路径、持久大小一致、owner 有效且删除前复核仍为同大小文件的叶节点。未知兄弟文件和目录不删除，释放量只累计后端确认删除的叶大小。账号 85%/70%、点播 200 GiB 底线及保留至少 70% 的保护继续适用。到期队列若指向目录，必须证明完整叶清单恰好等于全部受影响登记对象；错配短剧只移除其登记文件。`cleanup --enforce-quota` 默认不动到期队列，除非显式附加 `--with-expiry`。

`cleanup.py` 的 `_delete_registered` 统一配额、到期和错配清理。还原 STRM 为 pending 后再次读取保护、引用、队列和目录，逐条复核原行、入口和目标证据。后端明确成功后才在事务内标记 `cleaned` 并结束活动队列。Jellyfin 图片元数据的引用解析、外部根映射、完整目录预检和二次引用检查由 `metadata_cleanup.py` 独立持有，调用方直接导入，不再经旧清理模块转发。两类删除均受维护锁及各自的引用、身份和路径门禁保护。引用样本不足、数据库不可读、未映射路径、缺失引用文件或遍历遇错均停止删除。详情见 `docs/unified-migration.md` 与 `workbench-operations.md`。

## 通知设置

认证后的管理台「通知」页可将 Telegram Bot 凭据与观看提醒开关原子保存在共享数据目录的私密 `0600` 文件中；环境变量在首次网页保存前作为回退，一旦保存损坏即停止投递而非静默回退旧凭据。管理接口绝不回显 Bot token，测试消息带持久冷却限流，见[通知设置](notification-settings.md)。

## 容器与元数据边界

全家桶由 `deploy/compose/compose.all-in-one.yml` 统一指定 API、Worker 和一次性 `init-volumes` 的镜像。初始化在无网络、只读根且仅保留 CHOWN 能力的短生命周期容器中进行。它只挂载 OpenList 和影院卷，先检查两个根目录，再把空的 root 所有目录分别交给 UID 1001 和 10001。已属于正确用户的目录保持原样。拒绝符号链接、非空且属主异常的卷以及权限不足的目录。OpenList 和 Jellyfin 等待初始化完成，API 等待 OpenList 健康，Worker 等待 API 健康。

`VOD_OPENLIST_INTERNAL_DOWNLOADS` 默认关闭，全家桶默认开启。公开播放链接仍按 `OPENLIST_PUBLIC` 生成。服务端读取时，`download_http` 校验公开下载前缀，仅对匹配的 `/d/` 读请求替换为同实例的 `OPENLIST_API` 前缀，再次校验目的地址，保留路径、查询和 Range 请求头。该开关参与媒体缓存版本。详见[网络配置](quickstart.md#局域网与容器内下载)。

CLI 默认启动单进程 Uvicorn。公开容器默认以非 root UID `10001`、只读根文件系统、独立 `/data` 持久卷、32 MiB `/tmp` tmpfs、丢弃全部 Linux capabilities、`no-new-privileges`、256 MiB 内存与 128 进程上限运行，详见[安装、配置与运维](quickstart.md)。

孤立元数据与图片清理默认关闭：只有当 `JELLYFIN_METADATA_LIBRARY_DIR` 与 `JELLYFIN_METADATA_LIBRARY_PREFIX` 同时显式配置，且所有额外本地图片目录均在 `JELLYFIN_METADATA_EXTERNAL_ROOTS` 中声明为互不相交、真实解析不逃逸的普通文件路径后方可执行；遇到未知命名空间、权限错误或悬空逃逸符号链接一律 Fail-Closed 终止。

## 同源 WebUI V4（4.0.0）

`apps/admin/src/` 为唯一前端源码。Vite 8 构建 Preact/TypeScript strict 组件；点播及 11 个管理路由通过五个业务分片懒加载，管理导航分为三组。共享 core 管理唯一 HTTP、会话 epoch、per-key 请求序列、AbortController 与格式化；Signals 管理内存会话、主题、路由、确认框、反馈和后台任务，页面使用统一 scope/dirty hooks。

V4 使用全宽影院与管理工作台双模式壳层；桌面管理侧栏、吸顶顶栏、手机遮罩抽屉与浅深主题共用设计系统。桌面全部功能面板和移动抽屉共用焦点循环、背景 inert 与关闭回焦，关联实际面板 ID；抽屉内部纵向滚动。影院作品/选集与真实四步进度组成主从双栏，顶栏由页面发布的真实 Hero 可见性驱动。搜索、配置及维护以就近反馈和业务弹窗组织；断点和具体视觉以 `DESIGN.md` 为准，生产仍不运行 Node。

`apps/admin/scripts/build.mjs` 对 Vite 中间产物拓扑排序，先重写依赖，再以最终文件字节 SHA-256 前 12 位命名。当前生成 10 个资源（9 JS、1 CSS），构建限定 8–12，API/Hub 白名单上限仍为 32。静态及反引号动态 import 都必须闭合到 manifest；`--check` 无写入逐字节核对，不接受未 hash 原资源名。HTML 只使用相对 `admin-assets/`，保留静态版本锚点，拒绝内联脚本和样式。Node 仅为构建/测试依赖，运行态仍是 Python 静态响应。

管理 API 兼容 Bearer 请求。工作台通过登录换取 HttpOnly、SameSite=Strict 会话，管理操作续期，30 天无操作后过期。Cookie 写操作检查同源 Origin。服务端按登录标识吊销全部续期副本，页面区分已确认退出、吊销存储失败与无法确认。详见[会话与恢复约束](../SECURITY.md)。

影院各栏目、搜索和详情共用 `#cinema`。路由器只向浏览器历史写入索引与规范化 hash。`state/cinemaHistory.ts` 在内存中保留最近 50 条离开的影院视图，关联栏目筛选、滚动位置和焦点。进入作品时保存搜索关键词、作品结果与纠错信息，网盘分享、片源和操作凭据不随历史条目保存。刷新、退出和重连均清空内存记录。

影院分片库与作品详情；选作品/季集/版本清理旧片源和播放器，海报缺失或失败使用确定性深色文字封面。未完成任务跨页恢复完整作品与任务上下文，登出后不恢复旧会话任务；试播只允许同源 `/play` 并保留反代 BASE。任务中心记录独立显示只读 `operation_title` 和安全 `scope_summary`，有活动任务且页面可见时轻量轮询；这两个字段不写回运行存储，不包含路径或 URL。

能力目录保留四维真实状态，并显式返回 `domain` 与 `scope_mode`，前端不靠正则猜测。维护只接受服务端登记作品或全局 scope；范围/参数变化作废预检，执行仍提交冻结 `preview_id`、revision、幂等 key，复用原共享 worker 队列。外部库只读 WAL-aware 访问、原 library/work 锁、观看/收藏保护、原子元数据写入和未知 intent 阻断均保留；没有任意命令/路径/URL 执行器或直接 Jellyfin SQL writer。

集成、任务、通知和识别记忆保持独立 revision。Sources 的 revision 为 snapshot fingerprint：GET 返回、V2 PUT 提交，在注册表 RLock 与配置旁共享 flock 内重新读取、比较并原子替换；409 保留编辑输入。旧省略 revision 的调用仍兼容，磁盘配置仍 `{version,nodes}`。该 CAS 不改变媒体锁、队列或 SQLite schema。通知 token 只写，成功保存清空新输入；测试 429 保留 Retry-After，不自动重试。

工作台设置与识别记忆文件独立于 SQLite schema 4；记忆编辑只影响未来识别。`auto_sync` 永久退役，人工单次运行不启用计划。实现细节见[前端开发](../apps/admin/README.md)、[统一职责](unified-cinema.md)、[能力覆盖](workbench-coverage.md)、[维护操作](workbench-operations.md)和[偏好](workbench-preferences.md)。隔离、发行包、容器、实际代理和设备播放各自验证，不能以 UI 或 fixture 成功推断部署完成。

## 现代影音列表与无框工作台

片库和发现使用整页海报网格；作品搜索在独立原生弹窗中按容器宽度排布，普通/AI/网盘查询的加载、失败和结果在同一窗口呈现。编辑关键词取消旧搜索并清除其结果、反馈与纠错元数据；独立 AbortController 和现有 list generation、per-key scope 共同阻止迟到响应。失败重开保留关键词并清除错误，成功结果继续保留；刷新片库在请求开始时复位搜索状态。普通成功数量仅由结果标题表达。候选源与包内文件保留分隔列表，所有业务弹窗由公共组件约束尺寸，页面留白规则排除 `dialog`。TMDB 图片懒加载，无图/失败使用确定性文字封面；详情只显示一套选季。稳定 ID、同源 CSP 和 API 语义继续保留。

吸顶筛选及分节导航使用不透明主题表面并按实际顶栏定位；生命周期不再为已移除的页签预留偏移。宽于 730px 的精细指针控件至少 36px，触屏和窄屏至少 44px，复选框通过完整标签提供点击区域。选中态使用动作背景与文字色配对，追更长标题允许收缩换行。实现与专项回归见 [UI 样式修复](ui-style-fixes-20261223.md)，后续上线见[匹配器 4 验收](source-identity-validation.md#本机上线与验证)。


本轮四个新增原生适配器只完成合成 transport/临时状态的协议与共享流程验证，尚无真实账号云写、删除、OpenList 映射或物理播放器验收；测试、构建、隔离安装和部署各自留证，不能以 fixture 成功声明生产已切换。

运行锁身份保护使用独立的 drive-runtime schema 2（与 SQLite schema 4 分离）。普通复制恢复或旧 schema 1 状态须在全部 API/Worker/旧写者停止后，先用 `quark-vod drives rebind-locks` 只读预检，再以冻结摘要、`--apply --writers-stopped` 显式重绑锁并轮换全部运行代次；保留驱动状态、账号和 owner。不得删标记或在线重建锁。完整步骤见[驱动离线恢复](drive-plugins.md#离线重建锁绑定)。
