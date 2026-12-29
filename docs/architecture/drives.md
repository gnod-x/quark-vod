# 网盘、转存与归属

[系统架构](../architecture.md) / 网盘、转存与归属

## 转存与存储边界

作品身份由共享 `source_identity` 结构化内核判断，不以搜索分数代替文件身份；`source_selection` 统一候选分数、TMDB 与 NFO 上下文合并、同季来源提示、精确分集选择和不完整扫描结果。手动点播、首次上架、片源核验与追更复用这些能力，各自保留是否发布、确认或转存的业务策略。季集匹配依赖 exact episode table，未创建 NFO 的作品也可使用同一分集证据。私密 `source_bindings` 在主库之外保存经冻结确认的目录/精确文件映射，有界模型建议始终需要用户确认；接口、失效和持久协议见[资源身份解析](../domains/source-identity.md)。

搜索只返回候选，不启动云写。`source_identity` 严格核对作品、年份、季集和版本，画质/大小不能覆盖身份冲突。`ShareInspection` 负责完整枚举和精确选片，`TransferService` 在此基础上管理作品锁、保存和恢复分发，保存确认交给 `transfer_confirmation.SaveConfirmation`。`Drive` 把账号核验、分享 session、提交/任务查询、原生目录和精确文件操作交给适配器。五盘及受信任插件均由注册表组合为 `TransferService(drive)`。业务入口与原生操作通过 `service.drive` 显式分开。新任务按分享，已保存播放、恢复、清理、自愈和重置按持久 `pan_type` 分发；历史空类型仅兼容夸克，未知或未启用网盘拒绝。跨盘换源仍拒绝，夸克专用配额扫描/治理和外挂字幕等未因此变成通用能力。分层与接入见[多网盘公共流程](../domains/multi-drive.md)。

夸克写入后端保留旧 Cookie 接口和官方 Skill 使用的 OAuth/Open API：`QUARK_SAVE_BACKEND=auto`（默认）仅在显式配置 `QUARK_OFFICIAL_ACCESS_TOKEN` 时选官方接口，否则保留旧链路；`official` 模式缺少 OAuth token 会 Fail-Closed。两套凭据相互独立，Cookie 仍用于当前分享读取和写入后的目录核验。

Cookie 控制请求限定 `https://drive.quark.cn:443` 并拒绝所有重定向。原生和分享目录的分页总数
读取响应顶层 `metadata._total`，兼容 `data` 内的 `_total/total`；所有已提供总数必须合法且一致。
目录仍须稳定分页、唯一名称/FID、有效类型与尺寸；缺少总数或异常响应不能证明对象缺失。
显式主账号/侦察账号来源的摘要绑定滚动 Cookie，替换或清除来源会作废旧 token 和目录缓存，
拒绝迟到旧响应。可选私密 Cookie state 文件升级为 schema 2；无来源绑定的旧平面状态不恢复登录，
SQLite 与 drive-runtime schema 不变。

官方 OAuth 浏览器流程由 `/api/admin/quark-official/oauth/*` 提供，并沿用管理 Bearer 鉴权。`page_code`、临时会话和授权码只留在 API 进程内；浏览器仅获取夸克授权页 URL、短期会话 ID 与状态。Access/refresh token、过期时间及 device ID 通过 `runtime-settings.json` 的原子 `0600` 写入保存，响应只提供是否已配置及来源。服务端在 access token 临近过期时用 refresh token 轮换并持久化新凭据；对于官方明确的 HTTP 400、`status=-1`、`errno=11001` 且无任务数据的前置鉴权拒绝，也会在服务端 OAuth 配置下串行强制续期并最多重试原请求一次。未配置续期凭据或续期后仍被拒绝会作为确定未受理错误清除本次 intent；其它未明确分类的 HTTP、网络和响应异常继续保留 intent。后台定时续期及 11001 强制续期在落盘时核对原 access/refresh/device 快照，跨进程或新授权导致快照变化时保留已提交凭据，清除登录不能被迟到续期恢复。OAuth 不替换 Cookie。单账号只保留最近开始的一次浏览器授权，新 start 在联网前推进代次并废弃旧会话；迟到的旧 start 不能重新登记，旧 poll 即使未收到显式 cancel 也不能覆盖新凭据。单会话最多一个在途 poll；网络交换结束后，取消、过期检查与凭据提交使用同一会话锁。交换或保存失败会丢弃会话，须重新开始授权，不留下永久 checking。

未知拉丁字母译名的单集文件名，只有在通过季、集、年份与版本技术后缀核验后，才允许从同次枚举的父目录名称继承精确作品标识。通用压制组后缀可接受，但明确的剪辑/版本标签（如 `Director's Cut`、`Theatrical`、`Extended`、`Unrated` 以及冲突的编号 `Version/Part`）构成严格身份冲突；纯技术类 `Remastered` 或兼容分片标记不单独否定精确分集匹配。解析与挑文件共享确定性的 `episode_rules` 模块；日历日期不拆成集数，综艺期数与上/中/下分段按服务端 TMDB 分集或精确本地 NFO 映射，不能按经验或倍数公式猜测集数。文件带日期时必须一致，同日附加内容不继承正片身份；有限字形转换仍须证明完整作品、季号和精确文件，详见[综艺匹配边界](../domains/share-profile.md#综艺期数上下段与日期)。

首次保存、普通接续、换源与隔离恢复使用同一确认流程。新提交先持久化父目录摘要、精确目标与 `save_intent`，收到有效任务 ID 后再记录。各盘保存前复核原父目录内的精确文件身份，只提交一个文件；分页不完整、鉴权/网络错误及未知返回都不能作为目标缺失或未受理的证明。115 分享接收没有任务查询协议，结果未知只核验原目标；百度缺任务 ID 时同样不重发，天翼完成状态缺明确失败计数仍保持 unknown。官方 Open API 的任务 ID 以 `official:` 前缀与旧 Cookie 任务区分；请求超时、HTTP 中断或进程重启，下次恢复会先核验已记录目标与任务状态，禁止盲目重新提交。重命名已转存文件前也会先保存所属网盘的稳定文件 `fid`，即使过程意外中断仍可精确找回文件。转存完成入库与到期清理队列入队处于同一个 SQLite 事务内。完成转存记录独立于播放就绪状态与 Jellyfin 激活状态；当某条记录仍有未决 `save_intent` 时，管理重置接口返回 HTTP `409` 并保留恢复状态，待原流程核验终态后才允许重置。

官方保存省略来自 Cookie 分享枚举的可选 `fid_token_list`，不混用两套 token。HTTP 错误默认仍为未知；仅 HTTP400 且结构化 `status=-1/errno=41020`、无任务数据的文件 token 校验拒绝可确认为未受理。提交、任务查询及目标核验阶段写入私密有界诊断，不保存原始响应或凭据。缺少任务 ID 且目标不存在时返回 `transfer_manual_review`。管理员明确接受重复风险后，可通过冻结核验启动独立恢复候选，保留旧 intent，沿用换源 journal、发布 receipt 和全部保护锁；不新增 schema、调度器或自动超时重提。详见[转存恢复](../domains/transfer-recovery.md)。

`DrivePaths` 统一每盘的写挂载、播放挂载与点播根目录。原生授权和 OpenList 必须是同一真实账号，原生根目录 ID 与读写完整路径须指向同一目录；百度根标识使用网盘内规范绝对路径。启用网盘的点播根路径不可相同或互相包含；百度保存目标还须是经 `folder_id` 回映射核实的直接 `vod_…` 子槽位。只读账号/原生目录检测不证明 OpenList 挂载正确。

`MountedDrive` 共享受限 HTTP、路径映射和精确目录操作；各新增驱动原生创建、枚举、重命名/删除自己的文件，再由 OpenList 提供播放直链与建议性刷新。`QuarkDrive` 直接使用注入的 OpenList 客户端执行 `mkdir/direct_url/refresh_path_tree/remove`，创建和删除都须明确返回 `True`。任何建目录/删文件失败都阻断生命周期；刷新不是存在性证明。内建驱动 HTTP 使用源码限定的 HTTPS 主机，外部驱动的主机声明须与审阅后的 manifest 一致；公共 HTTP 禁止重定向和自动重发云写，可信插件本身仍不是沙箱。

旧转存记录省略年份时，只有现有唯一 STRM 映射能将其恢复到规范作品；最终完成校验使用同一规范标题，同时精确核对分类、季集、版本和远端路径，不放宽 owner 或驱动代次。

非标准后缀大文件的格式探测只信任精确的 `206 bytes 0-63/<持久对象大小>`、64 字节未压缩响应；HTTP 200、HTML/JSON/XML、错误长度与范围均为未知。只有少量明确的非视频签名才进入终态拒绝，未知格式保留文件和 intent；Ogg/ID3 不能据此认定非视频。详见[转存恢复](../domains/transfer-recovery.md)。

[原生网盘 API 传输](../../apps/server/src/quark_vod/engine/drives/drive_common.py)请求 `Accept-Encoding: identity`，同时接受上游返回的单流 gzip、x-gzip 或 zlib 封装 deflate。压缩输入和解压输出各限 8 MiB。未知编码、截断、损坏或流结束后还有数据均拒绝。媒体 Range 请求仍要求未压缩响应。

## 网盘驱动的发现与接单门禁

`drive_plugin_bundle.py` 从管理员维护的本机目录发现单文件驱动安装包（`manifest.json` + `adapter.py`），扫描只校验格式、语法、文件身份和摘要。显式加载后，可信 Python 类继承 `MountedDrive`、使用 `api_version=1` 并交给同一 `TransferService`；无 Web 上传、远程 pip 或依赖下载入口，代码以服务进程权限执行。搜索提供方继续只返回候选，不能充当网盘协议。

`infrastructure/drives/runtime.py` 在 `DATA_DIR/drive-runtime/plugins.json` 持久保存接单状态与不可变 generation（文件 schema 2、0600），通过跨进程控制锁与每盘 `flock` 保护 `active/draining/unloaded`。drain 停止新操作，已持有租约的调用继续；卸载前须空闲，resume 可取消 draining。load 创建新 generation，旧实例不能取得新资格。busy 是持锁网盘调用的即时状态，不代表物理播放连接数或全部云端任务。

内建五盘也使用这套门禁，初始 active；四个新增原生账号的默认 disabled 和外部账号的显式 enabled 与驱动接单状态分别管理。`GET /api/admin/drive-plugins` 只读发现；带 revision 的 PUT 负责 load/drain/unload/resume，外部加载同时核对候选 bundle/digest，冲突不自动重提。接口统一 Bearer，UI 复用 Dialog、scope、dirty 与 CAS 保护。

API/Worker 共享插件目录、运行状态、账号配置与 owner 树；`VOD_DRIVE_PLUGIN_DIR[_FILE]` 指定插件目录，默认 `BASE_DIR/drive-plugins`。每个进程按已登记摘要导入代码，扫描不执行；卸载通过门禁阻止旧引用继续调用，不强杀在途操作。详细格式、更新与恢复流程见[网盘驱动插件](../drive-plugins.md)。

`LeasedOperations` 让服务和适配器的公开方法在调用时核验同一代次，预先取得的方法也受控。`media_api.py` 对 `/media` 及绑定 `transfer_id` 的 `/clean` 重新获取片库和驱动租约，覆盖当前记录、owner、代次及媒体版本检查和首个上游响应的打开。绑定的 `/clean` 必须精确匹配播放挂载 URL。旧独立链接仍校验来源，卸载不撤回已打开的主机流和服务外直链。

## 原生任务的持久账号归属

`drive_owners.py` 在 `DATA_DIR/drive-owners/<STATE_DB绝对路径摘要>/<transfer-id>.json` 私密保存网盘、账号、根目录和读写映射。夸克同时绑定 OpenList 服务，其他原生盘绑定内部盘及根 ID，外部驱动还绑定实现摘要。新版本不能自动接管旧任务。重新加载原摘要后仍须核对原账号和目录。

新提交写入 `destination`（规范父路径与原生目录 ID 的 SHA-256），目标回读后写入 `object`（目标 FID、大小、写路径摘要）。旧 owner 按已有证据读取。历史夸克无绑定仍允许兼容读取，不能删除。无历史目标 FID 的已完成记录仅允许管理员通过[冻结摘要认领](../domains/transfer-recovery.md#夸克历史归属核查)补齐归属。其他盘已有远端对象或未决意图时缺少绑定即停止。归属冲突不能通过改配置、补认领或删除 owner 解除。详见[夸克对象归属与清理](../domains/transfer-recovery.md#夸克对象归属与清理)。

备份要保持状态库绝对路径关系，同步保留 WAL 一致快照、完整 owner 和运行树、初始化标记、原插件、私密设置及凭据来源、STRM/NFO。按原状保留 `drive-settings.json` 的存在或缺失状态。

## 验证与恢复限制

本轮四个新增原生适配器只完成合成 transport/临时状态的协议与共享流程验证，尚无真实账号云写、删除、OpenList 映射或物理播放器验收；测试、构建、隔离安装和部署各自留证，不能以 fixture 成功声明生产已切换。

驱动锁绑定文件系统中的具体对象，复制后身份可能改变。恢复时按[离线重建锁绑定](../drive-plugins.md#离线重建锁绑定)处理。
