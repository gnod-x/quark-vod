# 迁移现有家庭影院（hometheater）部署

4.0.0 使用 SQLite schema 4，支持阿里、115、天翼、百度原生适配器，四盘默认关闭。升级不会自动改动现有宿主机、cron 表、Docker Compose 项目、媒体库目录、账号凭据或已暂停计划。正式切换生产前，应先在隔离环境中完成验证；one 上的合成 fixture 尚未证明真实云端保存、删除和终端播放可用。

## 迁移准备

已有 3.7 部署不要运行新装脚本。全家桶升级前核对原项目名和命名卷，显式保留双挂载的 `QUARK_PLAY_MOUNT` 和 `QUARK_PLAY_ROOT`。复用同一读写挂载仅适用于新装或已经确认映射一致的场景。如果原 OpenList 需要通过公开代理读取文件，保留原地址并设置 `VOD_OPENLIST_INTERNAL_DOWNLOADS=false`。旧版服务器保存的配置优先于 Compose 默认值。单独的初始化容器遇到非空卷属主不符会停止，先按[启动排错](quickstart.md#初始化和排错)核对挂载，严禁重置或删除卷。

1. 盘点当前实际运行的 API 安装包/镜像、宿主运维脚本、运行时环境文件、定时任务、Jellyfin wrapper 挂载路径及所有可写目录。
2. 停止所有旧写入方，使用 [SQLite 在线备份](quickstart.md) 保存含已提交 WAL 的一致快照，校验完整性。复制一份到隔离环境，演练版本升级、重复启动及失败回滚。保留原目录权限和下面列出的完整恢复集。
3. API 与独立 Worker 必须安装同一候选版本，显式传入环境文件或环境变量，共享同一数据目录、私密配置、owner 树及相同的状态库绝对路径；严禁把真实凭据复制到源码、公开示例或构建上下文中。
4. 显式映射现有数据、媒体库与 Jellyfin 目录，保留文件属主、ACL、容器资源限额、播放地址与播放器可见路径。

## 配置说明

API 与独立 Worker 均支持 `--env /绝对路径/private.env` 与 `--data-dir /绝对路径/runtime`。基础路径及接入凭据可由部署环境提供，或通过 WebUI「配置与集成」保存在 `DATA_DIR/runtime-settings.json`；四个新盘的独立设置保存在 `DATA_DIR/drive-settings.json`（`0600`），已保存字段覆盖环境默认值。任务计划与 AI 路由由「任务中心」持久化管理。恢复与状态核验命令必须在原 Worker 的 PID 命名空间内执行——宿主 CLI 不能因为看不见容器内 PID 就误判容器内任务已停止。

常用集成环境变量如下（基础连接与 TMDB/Jellyfin 设置也可直接在 WebUI 中维护）：

| 变量 | 用途 |
| --- | --- |
| `VOD_DATA_DIR`、`VOD_LOG_DIR`、`VOD_CINEMA2_DIR` | 既有状态、日志与 STRM 媒体库根目录 |
| `VOD_STATE_DB` | API 与 Worker 所见的同一状态库绝对路径；改路径会改变所有网盘的 owner 命名空间 |
| `VOD_DRIVE_<盘ID>_*`、字符串字段对应 `_FILE` | 四个新盘的启用、原生凭据与目录映射；`ENABLED` 默认 `0` 且不支持 `_FILE` |
| `VOD_DRIVE_PLUGIN_DIR[_FILE]` | 可选本机插件目录，API/Worker 使用相同目录内容及路径，文件来源的内容为目录绝对路径 |
| `VOD_JELLYFIN_ENABLED`、`JELLYFIN2_API_BASE`、`JELLYFIN2_KEY_FILE`、`JELLYFIN2_DB` | 可选即时保护与片库映射集成 |
| `VOD_JELLYFIN_PUBLIC_URL` | 浏览器访问 Jellyfin 的跳转基址 |
| `TMDB_API_KEY` 或 `TMDB_API_KEY_FILE` | TMDB 元数据刮削凭据 |
| `OPENAI_API_KEY_FILE` | AI 接口凭据（Web 页面不直接接收/保存该密钥） |
| `VOD_HOST_TRADITIONAL_ENABLED` | 旧实例兼容占位开关；保持 `false`，`auto_sync` 已永久退役 |
| `VOD_HOST_SOURCE_DIR`、`VOD_HOST_VIDEO_ROOT` | 经审阅宿主机适配器使用的显式只读片源挂载根 |
| `VOD_HOST_JELLYFIN_CONFIG`、`VOD_HOST_JELLYFIN_DB`、`VOD_HOST_JELLYFIN_API` | 仅作旧兼容参数参考；勿恢复已退役旧实例 |
| `VOD_HOST_JELLYFIN2_CONFIG`、`VOD_HOST_JELLYFIN2_LOG_DIR`、`VOD_HOST_JELLYFIN2_METADATA_DIR` | 现役 Jellyfin2 显式宿主路径 |
| `VOD_API_BASE` | Worker 访问 API 的地址；Compose 默认 `http://quark-vod:8099` |
| `VOD_HOST_RSS_URL` | 推荐 RSS 订阅地址（留空即不启用） |
| `VOD_HOST_FFMPEG_BINARY`、`VOD_HOST_FFPROBE_BINARY` | Worker 任务运行期使用的工具路径，默认 `ffmpeg`/`ffprobe` |
| `VOD_HOST_RSS_OUTPUT_DIR` | 可写推荐输出目录，与前端静态资源隔离 |

可选宿主路径权威定义见 `integrations/hometheater/paths.py`。宿主机目录不会自动对容器可见：需挂载至对应容器路径；`*_FILE` 指向的凭据文件须在 API 与 Worker 中均只读挂载并可读。公共 Compose 提供的 `worker` profile 不替用户猜测媒体库与宿主工具挂载；切勿仅为了方便运行工具就把 Docker socket 挂进通用容器，必要时在宿主机受控运行对应集成即可。

## 多网盘状态与 owner 迁移

四个新盘需要各自的原生授权、真实账号 ID、已有点播目录及对应 OpenList 读写挂载；挂载 OpenList 不替代原生分享保存授权。驱动 ID 为 `alipan`、`p115`、`cloud189`、`baidu`，默认全部关闭，配置与 API 见[多网盘接入](quickstart.md#多网盘接入默认关闭)。百度的 `root_id` 是盘内已有绝对路径，其余三盘使用原生目录 ID。

多盘适配不新增 SQLite migration。历史空或 NULL `pan_type` 仅兼容旧夸克；新任务按分享所属盘创建，已有任务按记录的 `pan_type` 和不可变 owner 恢复、播放及删除。未知、禁用或不匹配的驱动不回退夸克，跨盘换源明确拒绝。

切换前在停止所有写者的窗口同步保留 SQLite 一致快照、`DATA_DIR/drive-settings.json`（存在时为 `0600`，缺失时保留缺失记录）、其他私密配置与外部 `*_FILE` 来源，以及 `DATA_DIR/drive-owners/` 与 `DATA_DIR/drive-runtime/` **完整目录树**、原插件安装包、原属主和权限。每份 owner 文件为 `0600`，是任务归属的业务权威，不能当缓存清理。记录 API 与 Worker 实际解析的 `DATA_DIR`、`VOD_STATE_DB` 绝对路径，以及账号、原生目录与挂载对应关系；这些记录也应私密保存。

owner 路径为 `drive-owners/<指纹>/<transfer-id>.json`，指纹由 `sha256(os.path.abspath(STATE_DB).encode()).hexdigest()[:24]` 计算。API 与 Worker 必须看到同一状态库绝对路径并共享完整 owner 树。同路径恢复应保持原映射；跨机或容器改路径会改变指纹，即使数据库原样复制也不会自动发现旧 owner。

迁移时逐条保留原绑定。新提交的 `destination` 固定规范父路径与原生目录 ID 的摘要，`object` 保存目标 FID、大小与写路径摘要。旧 owner 按已有字段复核。历史夸克无 owner 可兼容读取，迁移时禁止自动认领或删除。确需恢复的旧任务另按[夸克历史归属核查](transfer-recovery.md#夸克历史归属核查)逐批确认，不得用认领命令绕过跨路径迁移。回滚前还要核对目标版本能否识别新增证据，冲突任务暂停。详见[保存确认流程](transfer-recovery.md#保存确认流程)。

确需改路径时，先停 API、Worker 与其他共享写者，核对数据库 transfer ID、真实账号、原生根目录、读写映射与旧 owner，再显式迁移路径对应关系并逐项核验；当前没有自动迁移命令。已有保存意图或远端状态的新盘任务在 owner 缺失或不一致时停止继续操作，不能删除 owner、重建空 owner 或换账号“解锁”。保留完整旧恢复集，核验通过后才恢复任务。

切换后先用 `GET /api/admin/drives` 核对配置；准备启用某盘时显式启用，再执行 `POST /api/admin/drives/{drive_id}/test`。检测只读账号与已有目录，不保存或删除媒体；鉴权仍可能续期、注册设备会话或轮换私密令牌。随后分别验收一次受控保存、字节读取、播放与 seek，不能用只读检测或 fixture 代替。新盘设置不改变调度开关。

### 插件安装包与运行登记

本机网盘安装包仅含可信的 `manifest.json` 与 `adapter.py`，由管理员放文件；扫描不执行、加载需显式授权，不提供 Web 上传或远程安装。详见[驱动插件迁移与恢复](drive-plugins.md)。API 与 Worker 使用同一安装版本、插件目录、`drive-runtime/plugins.json`（schema 2、`0600`）和每盘 flock；这不新增主库 migration。

内建五盘与外部驱动的接单状态为 active/draining/unloaded，账号 enabled 独立控制。切换插件版本先 drain、等待在途网盘调用结束，再 unload/load；busy 不统计播放器连接。每次 load 的 generation 作废旧实例，drain 后可 resume，不能强杀操作或删除运行状态“解锁”。

外部任务 owner 额外绑定实现摘要，新摘要不能自动接管旧任务。保留旧安装包以便在原摘要、账号和根目录仍一致时重新加载恢复；回滚/迁移必须同时恢复匹配的运行登记、完整 owner 树和插件源码，不能只恢复数据库。

播放器边界也须单独验收：新 `/media` HEAD/Range 与带 `transfer_id/v` 的 VOD `/clean` 重核验代次和owner，但旧/独立 clean URL 继续原同源主机白名单，已打开纯主机字节流和外部OpenList直链不被卸载撤回。不能把排空/卸载写为强制终止当前视频或全盘授权撤销。

## 共享私密文件的切换检查

本轮保留 SQLite schema 4、drive-runtime schema 2 和既有私密文件名。停写并按[完整恢复集](quickstart.md#多网盘完整恢复集)核对权限、任务参数、换源和字幕日志、子目录路径及网盘门锁。旧运行设置不合法时，当前代码会在加载阶段停止。应在隔离副本上核查有效用户、权限、容量和文件内容，不得用启动默认值或空文件覆盖。不同版本的 API、worker 和共享目录写者不要混跑。

## 切换运行

1. 验证网页与基础配置期间，先保持全部新调度任务关闭；保留原本暂停的任务（尤其是 `ai_night_worker`），不要恢复已退役的 `auto_sync`。明确提交 `manual_run` 只单次执行而不启用计划。
2. 每个数据目录只能有一个调度持有者：使用常驻进程 `quark-vod jobs worker --execute` 负责定时与网页排队任务。`worker --once` 仅用于隔离单次检查，它会在任务期间持有 worker 锁，若任务耗时较长会阻塞后续调度检查，切勿用每分钟 cron 循环调用 `worker --once`。
3. 按配置路径保留断点、核心状态库、AI 缓存与已有片头片尾规则。使用 `python -m quark_vod.integrations.jellyfin --output /path/to/wrappers` 导出播放 wrapper 脚本并挂载进 Jellyfin 容器配置编码器路径；第三方 `ffmpeg`、`ffprobe`、`jq`、`curl`、`timeout` 须在 Jellyfin 运行环境内独立存在（通过 `FFMPEG_BINARY`、`FFPROBE_BINARY`、`FFPROBE_JQ`、`VOD_CURL_BINARY` 指定）。
4. 逐项核验配置重载、队列执行、锁冲突处理、优雅停止、已有 STRM 播放与一次受控转存；定时自然触发、整片解码、消息投递与用户终端播放须分别实测，不以合成 fixture 替代。

## 回滚方案

新 API 首次初始化时，`db.init_db` 取得 `BEGIN IMMEDIATE` 写锁。`state_schema.upgrade` 顺序执行缺失的迁移，完成结构检查后提交版本号。schema 4 迁移只合并同一转存下路径完全相同的重复活动清理记录，保留最晚期限。出现路径冲突立即回滚。任何迁移错误都要保留现场，核实冲突记录后再重试。

1. 停止 API、worker 和其他写者，保存当前数据库的一致快照和当前私密目录。核对 `PRAGMA user_version`、驱动种类及运行状态。
2. 目标程序支持当前 schema 与所有在用驱动时，可切换到对应的镜像、worker 安装和配置。3.7.0 会拒绝 schema 4，禁止只改版本号。
3. 需要回到 schema 3 时，先核对切换后的转存、观看和通知等增量。若已产生新写入，先在隔离副本对账并验证恢复方案，避免丢失未知网盘结果。还原同一时点的旧库、私密设置、owner、插件和运行状态，保留当前库及关联 WAL 文件。核对原路径和运行锁身份后再开放写入。

## WebUI V4 资源与设置迁移

3.4.0a1 将前端权威实现改为 Vite 8 + Preact + TypeScript strict，生产仍由 Python API 提供同源静态资源。部署不需要 Node/npm；源码开发和 CI 先 `npm ci`，再运行 `make web-typecheck web-test web-build web-check` 和格式门禁。不能部署未经构建的 TSX，也不能只拷 HTML 丢失其 manifest 资源。

4.0.0 的工作台使用 10 个静态资源。升级主库时保留搜索节点和任务计划。API 镜像与唯一 worker 的独立 venv 必须协调切换；旧 venv 不升级、不复用，新 venv 用 `python3 -m venv --copies` 创建。当前 FastAPI 的原生遥测要求 `opentelemetry-api<1.46`，全新安装须通过实际 HTTP 门禁，不能只检查导入或版本号。

最终资源名由 `apps/admin/scripts/build.mjs` 对最终字节 SHA-256 计算，不能采用 Vite 内部 hash 或手工重命名。当前 10 资源，构建限定 8–12，API 与 Hub 的 32 资源上限不变。相对 `admin-assets/` 保留 `/services/vod/` 前缀；反代必须转发合法 hash 文件、Bearer header、同源播放与安全响应头。先核对实际代理基线，再应用经过审阅的适配，不开放通用源码/文件代理。

V2 保留 5 组、11 路由、3 个兼容别名、`#tasks/<run-id>` 和稳定控件 ID。管理 token 仅留内存，刷新后重连；退出/重连中止旧请求，未保存设置离开会确认。影院未完成任务只在当前浏览器会话内恢复完整作品/job，上下文不是持久凭据或新业务数据库；网页试播仅使用同源 `/play`。

追更与清理使用 schema 4，WebUI 只通过 API 读写业务状态。保留私密工作台设置、冻结预检、payload/events、skip/people 未知收据和原识别记忆。集成、任务、通知、记忆继续各自 revision；冲突不会覆盖用户输入。Sources GET 新增 snapshot fingerprint revision，V2 PUT 提交并由服务端原子 CAS；旧客户端省略 revision 仍兼容，磁盘 JSON 仍 `{version,nodes}`。

通知 Bot token 仍只写，保存成功清空新输入；旧已保存 token 不回显。429 按 Retry-After 提示等待，不自动重发。其他 AI/Jellyfin/账号文件来源、禁用默认值和独立心愿单配置保持原约定。所有新写 opt-in 均不因升级、打开页面或人工单次执行自动启用。

发行前分别完成源码、前端确定性、wheel/sdist 仓库外非 editable 安装、真实 API/独立 worker、受限容器和代理核验。One 合成预览不是生产切换；真实云保存、通知接收、自然计划执行和用户设备播放仍分别验收。完成状态见[验收](web-ui-acceptance.md)，功能保护见[能力覆盖](workbench-coverage.md)与[偏好](workbench-preferences.md)。

驱动运行状态的恢复还须保留 `DATA_DIR/.drive-runtime-initialized` 私密初始化标记。已初始化后若 `drive-runtime/plugins.json` 或运行目录缺失，服务停止接单；不要删除标记来恢复默认状态。参见 `docs/drive-plugins.md`。

运行锁身份保护使用独立的 drive-runtime schema 2（SQLite 主库为 schema 4）。普通复制恢复或旧 schema 1 状态须在全部 API/Worker/旧写者停止后，先用 `quark-vod drives rebind-locks` 只读预检，再以冻结摘要、`--apply --writers-stopped` 显式重绑锁并轮换全部运行代次；保留驱动状态、账号和 owner。不得删标记或在线重建锁。完整步骤见[驱动离线恢复](drive-plugins.md#离线重建锁绑定)。
