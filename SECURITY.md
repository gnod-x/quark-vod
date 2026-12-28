# 安全边界

Quark-VOD 4.0.0 是单进程点播服务，可按需接入夸克、阿里、115、天翼、百度网盘及 OpenList、Jellyfin、搜索源。四个新盘默认关闭，升级、挂载 OpenList 或安装搜索插件都不会自动启用；当前适配验证使用合成 fixture，尚未完成真实账号的云端保存与播放验收。SQLite schema 为 4。

服务面向受信任的家庭内网、防火墙/VPN 之后或带认证的反向代理网关运行。管理员令牌用于保护运维管理接口，不构成多用户播放认证体系。

## 认证范围与首次初始化

管理接口接受管理员 Authorization Bearer 认证，WebUI 登录后也可使用独立签名会话 Cookie。环境变量 `VOD_ADMIN_TOKEN`、`VOD_ADMIN_TOKEN_FILE`，或首次启动时由 WebUI 初始化的令牌（以 `0600` 权限持久化到数据目录）保护全部 `/api/admin/*` 接口以及以下核心接口：

- `/stats`
- `/capability`
- `/preheat`

当服务端尚未配置任何管理员令牌时：

- 受保护的管理与统计接口返回 `503`（`admin_not_configured`）。
- 仅 `GET /api/setup/status` 与 `POST /api/setup/admin-token` 开放一次初始化设置：令牌须为 16 至 256 个可见 ASCII 字符（0x21–0x7e，不能含空白、控制字符或中文）；持久化成功后或通过环境变量已存在令牌时，任何后续初始化请求均永久返回 `409`（`admin_already_configured`）。
- 令牌缺失、格式错误或不匹配时返回 `401`，在路由处理函数执行前即拦截。

以下内置路由按设计无需 Bearer 令牌即可访问：

- `/health`、`/`、`/admin` 与 `/admin-assets/*`
- `/api/setup/status` 与 `/api/setup/admin-token`（仅未配置管理员令牌时允许写入一次）
- `/docs`、`/redoc`、`/openapi.json` 与 `/docs/oauth2-redirect`
- `/play`、`/pending`、`/media/{transfer_id}` 与 `/clean`

浏览器向 `POST /api/session/login` 提交管理员令牌后，服务端发放独立签名的 `qv_admin_session` Cookie。
直连默认使用根路径，应用挂载时使用实际根路径。门户将会话映射为 `qv_hub_session`，限定在 `/services/vod`。Cookie 使用 `HttpOnly`、`SameSite=Strict`，HTTPS 同时设置 `Secure`。同一主机的不同端口共享 Cookie 作用域。需要隔离信任域时使用独立主机名。
管理请求按 30 天滑动续期。同次登录的标识和原始签发时间保持不变，续期时间取请求获准时刻。服务端吊销覆盖同次登录的历史与并发续期副本。管理员令牌更换使旧签名失效。
Cookie 认证的有副作用请求要求 `Origin` 与当前请求同源。原管理员令牌不会写入 Cookie、浏览器存储、URL 或响应体。
`GET /api/session/status` 用于恢复页面状态。同源 `POST /api/session/logout` 吊销当前登录并清除浏览器 Cookie。记录只保存登录标识的摘要及保留截止时间，位于 `DATA_DIR/admin-session-revocations.json`，权限 0600。写入时清除到期项，超出 512 项会推进全局截止时间，部分较早登录也须重新认证。备份和恢复需保留此文件。

记录不可读、内容损坏或权限异常时拒绝 Cookie 登录。退出写入失败返回 503 `session_store_unavailable`，页面仍断开并提示核查。此时不能认定其余副本已失效。先检查数据目录和快照，必要时轮换管理员令牌。不要移除吊销文件来恢复访问。

私密设置采用[目录描述符和稳定锁](docs/architecture.md#私密文件与故障恢复)。只有文件确实缺失才允许采用对应的初始值。访问被拒、链接、权限异常、重复字段、非有限数和超限记录均不能授权操作。运行设置异常会阻止启动或显式重载。若更新后收到存储错误，先核对现行修订与收据，避免重复提交远端写入。显式挂载的环境密钥来源与服务自行维护的状态文件适用不同权限约定。

接口文档与 schema 路由仅暴露接口定义，不会绕过管理鉴权。`/admin` 页面是静态外壳，管理动作使用管理员 Authorization Bearer [SECRET] 或会话 Cookie。`/play` 可能触发已配置网盘的搜源与转存流程；`/media/{transfer_id}` 中的 `v` 参数用于标识片源版本，不是访问凭据。请勿将监听端口直接暴露到公网，跨不可信网络访问时请配合防火墙、VPN、TLS 及反代访问控制。

## 客户端只读联调

`/api/client/v1/capabilities` 和 `/api/client/v1/library` 只接受独立的设备 Bearer 凭据，默认未配置时拒绝访问。此阶段只支持一个联调绑定，可查看**整个实例已保存记录的标题、季集、分类、版本和大小等元数据**，不提供家庭资料隔离、正式配对、播放、点播转存或管理权限。不要把它作为多用户授权系统。

- 仅在受信环境内使用，每台测试实例和绑定使用不同的高熵随机值（32–128 个 ASCII 字母、数字、下划线或连字符）。优先通过 `VOD_CLIENT_BROWSE_TOKEN_FILE` 挂载私密文件；也支持 `VOD_CLIENT_BROWSE_TOKEN`，直接值包括空串优先于文件。不复用管理员令牌，二者相同时拒绝设备访问。
- 每次请求重新读取文件；替换或移除文件会使旧凭据失效。直接配置环境变量时，更新运行进程的环境并重启。客户端更换绑定后丢弃原作用域，不把凭据放进 URL、日志、选片引用或 SQLite 操作日志。
- 对外仅通过受保护的 TLS 网关放行确切设备路由，禁止携带凭据跟随重定向。旧媒体入口不受此设备授权控制，不要对设备同时暴露整个旧服务。已存条目引用既不是媒体授权，也不能用于其他 API。

## 签名链接与访问日志

`/clean` 会通过查询参数接收上游 OpenList 下载地址（其中可能包含短期签名）。默认 `quark-vod` 与兼容入口已关闭 Uvicorn 访问日志，流清理日志也不会打印来源或生成后的 URL。但前端反向代理、容器运行时、自定义 Uvicorn 启动方式或链路追踪中间件仍可能记录完整请求路径。请将访问日志视为敏感信息，对 `/clean` 禁用或脱敏查询参数，并控制日志读取权限与保留周期。

切勿将任一网盘的 Cookie、access/refresh token、设备会话材料、OpenList 密码、Jellyfin/TMDB 密钥、管理员令牌、提取码、带签名媒体 URL 或数据库副本暴露至源码库、Issue、截图、日志或测试样本。WebUI 只在登录请求期间持有管理员令牌，成功后清除 JS 内存副本；浏览器用独立的 HttpOnly 会话 Cookie 保持登录，不保存管理员令牌。连接页声明 `autocomplete="current-password"`，允许用户选择由浏览器密码管理器保存并填入管理员令牌；浏览器是否提供此功能及如何保存由用户的浏览器和密码管理器决定。

## `/clean` 流式清理代理边界

`/clean` 是受限的媒体流清理代理，而非通用 HTTP 抓取器：

- 首次请求的目标 Origin 必须匹配已配置的 `OPENLIST_PUBLIC` 或 `OPENLIST_API`，且路径位于 `/d/` 下载前缀下；拒绝 `.` / `..` 路径遍历、编码穿越、内嵌凭据或 fragment。可信管理员配置的 OpenList Origin 允许位于内网地址。
- 来自已配置 Origin 的重定向仍受 `/d/` 下载路径限制；跳转到第三方外部域名时，要求全部 DNS 解析结果均为公网可路由地址（拒绝私网/回环/保留网段），连接会固定已校验 IP，保持原始 TLS 域名校验，并禁用环境变量代理，防止 DNS 重绑定或 SSRF。
- 仅转发必要的 `User-Agent` 与 `Accept` 请求头，绝不向外部跳转或上游转发调用方的 `Cookie` 或 `Authorization`。
- 逐次仅处理单个字节区间（Range），以不超过 128 KiB 的流式分块读取，不将整部影片缓存在内存中。请结合网络与带宽限制保护播放端口。

服务端生成的 VOD `/clean` 链接附带 `transfer_id` 与 `v` 时，先核对记录版本、owner和驱动代次；`/media` 每次新的 HEAD/Range 也重新核验。没有任务关联的 legacy/独立 clean URL 继续按上述同源主机白名单工作，不因某个驱动卸载而撤销。已打开且只读主机URL的字节流可继续，外部OpenList直链不可由此撤回；卸载不构成全网盘媒体授权撤销或终止当前视频的保证。

## 搜索提供方、原生驱动与可选集成

JSON 搜索配置指定已安装提供方及其 HTTP 端点。允许可信管理员配置本地或内网盘搜服务地址（如 Compose 内的 PanSou 容器）；仅应允许可信管理员修改搜索配置并定期审阅节点地址。搜索插件只返回启用网盘的候选，不能通过 JSON 安装驱动、开启账号权限或替代公共 `TransferService` 的身份与文件核验。

通过 `VOD_SEARCH_PLUGINS` 显式允许的 `quark_vod.search` Python entry point 会在服务进程内执行，不属于沙箱隔离代码（可访问进程文件系统、网络与凭据），请只安装来源可信的扩展包。修改 JSON 节点支持热重载，安装或更新 Python 插件代码需要重启进程。搜索 Spider 和公共搜索 HTTP 入口拒绝源码注册的网盘分享域，不在搜索提供方中登录分享、交换令牌或解析媒体直链。

原生驱动的授权与分享请求使用各自源码限定的上游主机，拒绝将凭据自动重放到第三方重定向。账号 ID、原生点播目录和 OpenList 读写映射必须真实对应；新盘根目录不得与其他盘的根目录重叠。未知驱动、禁用驱动、凭据不匹配或 owner 不一致均停止操作，不回退到夸克。跨盘换源当前明确拒绝。

本机网盘插件目录通过 `VOD_DRIVE_PLUGIN_DIR[_FILE]` 指定，目录每包仅含审阅后的 `manifest.json` 与 `adapter.py`。发现只读文件、语法和摘要，不执行代码；显式加载或已登记驱动在各进程首次使用时会执行可信 Python，拥有服务进程权限，格式校验不是沙箱。路径拒绝符号链接、非普通/多硬链接文件及不安全写权限，无 Web 上传、远程安装或自动依赖下载接口。详见[驱动插件边界](docs/drive-plugins.md)。

内建和外部驱动使用相同的接单状态：drain 停新接单，等待在途网盘操作后才能卸载，resume 可恢复；busy 仅反映应用网盘调用，不统计物理播放器连接。共享 `DATA_DIR/drive-runtime/plugins.json`（`0600`）与每盘 flock、不可变 generation 阻止旧实例接管新加载。该状态与账号 enabled 分别管理，外部任务 owner 另绑定实现摘要，新摘要不自动接管旧记录。

AI、Jellyfin 和携带管理 Bearer 的内部 API 请求统一使用拒绝全部 30x 的 `api_http` transport，连接检测与实际业务保持同一策略；不得向重定向地址转发凭据或将写请求静默改成 GET。配置须指向最终 API 地址。OAuth 取消/过期会话在网络交换后重新核验，同会话提交与取消串行，失效会话不保存凭据。

默认独立安装模式不启用 Jellyfin 集成、AI 名称辅助、启动写探测、后台自愈与破坏性清理维护。

## 维护与云盘删除保护

所有破坏性维护均需显式启用开关并接入 Jellyfin 保护核验：

- 所有维护变更均获取共享互斥锁，若必需的播放保护或远端枚举检查缺失、不可读、结构异常或不完整，立即按 Fail-Closed 原则终止。
- 实际修改或删除前，按具体任务核查 Jellyfin 播放会话、收藏状态、未完播进度、显式置顶、近期访问 grace 期以及元数据引用。
- 恢复、播放与删除按持久 `pan_type` 及新盘不可变 owner 选择驱动、账号和目录；只有历史空 `pan_type` 兼容旧夸克。
- 各盘删除或回收语义不同，不能假定所有对象都进入可恢复的回收站；新盘操作只处理已确认归属的精确文件，不整库删除或清空回收站。不明保存结果不重提，无法完整枚举或核验的对象保留待查。
- 配额清理按 `playback_access`（回退至历史 `plays`）执行 LRU 淘汰：无访问记录优先淘汰，同时间较大目录优先。

## 私密状态与凭据保存

优先通过私密环境文件、`*_FILE` 只读凭据挂载或在认证后的 WebUI 中保存配置：

- 切勿将凭据文件纳入版本控制，并限制宿主访问权限；同一变量同时存在普通变量与 `*_FILE` 时普通变量优先，即使为空。四个新盘的字符串配置支持 `VOD_DRIVE_<盘ID>_<字段>_FILE`；`ENABLED` 不支持文件来源。
- 应用保存的 `DATA_DIR/admin-token`、`quark_cookie.txt`、`runtime-settings.json`、`notification-settings.json` 和 `drive-settings.json` 均为私密文件。通过目录文件描述符防符号链接遍历（`O_NOFOLLOW`）、互斥文件锁、`0600` 权限与 `os.replace` + `fsync` 原子写入；只写接口不回显秘密，网盘公开配置只返回凭据是否存在。
- `drive-settings.json` 中已保存字段覆盖环境默认值。保存使用 revision CAS，冲突不能覆盖用户新配置；秘密空值保留原值，显式清除才删除。阿里原生 refresh token 自动轮换仅在旧值仍匹配时原子替换，不增加公共 revision；环境与只读凭据来源不被自动改写。
- `DATA_DIR/drive-owners/<状态库路径指纹>/<transfer-id>.json` 同样使用私密文件读写机制与 `0600` 权限，绑定驱动、账号摘要、原生目录与 OpenList 读写映射。已有保存意图或远端状态的任务缺失或不匹配 owner 时会停止自动恢复、读取和清理。历史夸克无绑定可兼容读取，但不会自动授予删除权限。缺少历史目标 FID 的已完成对象须先经管理员[冻结预检并明确认领](docs/transfer-recovery.md#夸克历史归属核查)，后续清理仍须重新核验保护和准确对象。

`GET /api/admin/drives` 只读本地配置。`POST /api/admin/drives/{drive_id}/test` 只核验账号与已有目录，不保存或删除媒体，但鉴权可能续期、建立阿里设备会话或更新私密令牌。原有夸克 `POST /api/admin/capability/probe` 会执行唯一测试写入/删除；二者都不能替代端到端播放验收。

## 备份与跨路径恢复

完整恢复集包括 SQLite 一致快照、`drive-settings.json` 及其他私密配置、所有外部凭据来源、`drive-owners/` 与 `drive-runtime/` **完整目录树**、原插件安装包，以及 API/Worker 实际 `DATA_DIR`、`VOD_STATE_DB` 路径和原生目录/挂载映射清单。备份需保持权限并限制访问，不能只拷 SQLite 就宣称可恢复。

owner 的状态库路径指纹为 `sha256(os.path.abspath(STATE_DB).encode()).hexdigest()[:24]`。API 与 Worker 必须共享同一数据目录、配置、owner 树和相同的状态库绝对路径。跨机器或容器改了进程所见的状态库路径，即使数据库未变也会使用不同 owner 子目录。

跨路径迁移应停止全部写者，核对任务 ID、真实账号、原生根目录和读写映射，再显式迁移并核验 owner 对应关系；没有自动迁移命令，不能删除 owner、重建空记录或回退其他账号来解除保护。回滚代码继续保留当前数据库、owner、运行登记与原插件安装包；相同 schema 不代表旧程序支持新盘记录。恢复外部旧任务还须保持原实现摘要、账号与根目录，不能修改 owner 摘要或清空运行状态解除保护。具体操作见[安装与备份](docs/quickstart.md)和[迁移指南](docs/unified-migration.md)。

## 漏洞报告

如发现疑似安全漏洞，请通过仓库维护者私密联系方式或 GitHub Private Vulnerability Reporting 渠道私下反馈。切勿在公开 Issue 中披露漏洞复现详情、Cookie、密码、私有分享链接、签名媒体地址或数据库副本。

驱动运行状态的恢复还须保留 `DATA_DIR/.drive-runtime-initialized` 私密初始化标记。已初始化后若 `drive-runtime/plugins.json` 或运行目录缺失，服务停止接单；不要删除标记来恢复默认状态。参见 `docs/drive-plugins.md`。

运行锁身份保护使用独立的 drive-runtime schema 2（SQLite 主库为 schema 4）。普通复制恢复或旧 schema 1 状态须在全部 API/Worker/旧写者停止后，先用 `quark-vod drives rebind-locks` 只读预检，再以冻结摘要、`--apply --writers-stopped` 显式重绑锁并轮换全部运行代次；保留驱动状态、账号和 owner。不得删标记或在线重建锁。完整步骤见[驱动离线恢复](docs/drive-plugins.md#离线重建锁绑定)。
