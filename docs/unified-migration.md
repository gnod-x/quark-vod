# 迁移现有家庭影院（hometheater）部署

本版本提供 3.7.0 WebUI V4 工作台，不会自动改动现有宿主机、cron 表、Docker Compose 项目、媒体库目录或账号凭据。正式切换生产前，应先在隔离环境中完成验证。

## 迁移准备

1. 盘点当前实际运行的 API 安装包/镜像、宿主运维脚本、运行时环境文件、定时任务、Jellyfin wrapper 挂载路径及所有可写目录。
2. 任何涉及状态数据库 schema 升级的操作前，必须先停止全部旧写入方；生成并校验一份 SQLite 在线备份，完整保留 WAL 相关文件。3.3/3.4/3.5 工作台保持 schema 3；从 schema 2 升级需执行 migration 3。
3. API 与独立 Worker 必须安装同一候选版本，显式传入环境文件或环境变量；严禁把真实凭据复制到源码、公开示例或构建上下文中。
4. 显式映射现有数据、媒体库与 Jellyfin 目录，保留文件属主、ACL、容器资源限额、播放地址与播放器可见路径。

## 配置说明

API 与独立 Worker 均支持 `--env /绝对路径/private.env` 与 `--data-dir /绝对路径/runtime`。基础路径及接入凭据可由部署环境提供，或通过 WebUI「配置与集成」保存在 `DATA_DIR/runtime-settings.json`；任务计划与 AI 路由由「任务中心」持久化管理。恢复与状态核验命令必须在原 Worker 的 PID 命名空间内执行——宿主 CLI 不能因为看不见容器内 PID 就误判容器内任务已停止。

常用集成环境变量如下（基础连接与 TMDB/Jellyfin 设置也可直接在 WebUI 中维护）：

| 变量 | 用途 |
| --- | --- |
| `VOD_DATA_DIR`、`VOD_LOG_DIR`、`VOD_CINEMA2_DIR` | 既有状态、日志与 STRM 媒体库根目录 |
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

## 切换运行

1. 验证网页与基础配置期间，先保持全部新调度任务关闭；保留原本暂停的任务（尤其是 `ai_night_worker`），不要恢复已退役的 `auto_sync`。明确提交 `manual_run` 只单次执行而不启用计划。
2. 每个数据目录只能有一个调度持有者：使用常驻进程 `quark-vod jobs worker --execute` 负责定时与网页排队任务。`worker --once` 仅用于隔离单次检查，它会在任务期间持有 worker 锁，若任务耗时较长会阻塞后续调度检查，切勿用每分钟 cron 循环调用 `worker --once`。
3. 按配置路径保留断点、核心状态库、AI 缓存与已有片头片尾规则。使用 `python -m quark_vod.integrations.jellyfin --output /path/to/wrappers` 导出播放 wrapper 脚本并挂载进 Jellyfin 容器配置编码器路径；第三方 `ffmpeg`、`ffprobe`、`jq`、`curl`、`timeout` 须在 Jellyfin 运行环境内独立存在（通过 `FFMPEG_BINARY`、`FFPROBE_BINARY`、`FFPROBE_JQ`、`VOD_CURL_BINARY` 指定）。
4. 逐项核验配置重载、队列执行、锁冲突处理、优雅停止、已有 STRM 播放与一次受控转存；定时自然触发、整片解码、消息投递与用户终端播放须分别实测，不以合成 fixture 替代。

## 回滚方案

切回旧脚本或旧调度前先停止新 Worker，只还原受影响的代码、镜像、wrapper 与调度配置；**保留现有状态数据库与切换后的用户活动记录**，绝不能用升级前旧完整备份直接覆盖新近产生的转存记录、观看进度或通知配置；恢复前先核对版本与 SQLite schema 兼容性。

## WebUI V4 资源与设置迁移

3.4.0a1 将前端权威实现改为 Vite 8 + Preact + TypeScript strict，生产仍由 Python API 提供同源静态资源。部署不需要 Node/npm；源码开发和 CI 先 `cd web && npm ci`，再运行 `make web-typecheck web-test web-build web-check` 和格式门禁。不能部署未经构建的 TSX，也不能只拷 HTML 丢失其 manifest 资源。

3.7.0 的 V4 布局升级仍使用 10 个资源，不迁移 SQLite、不改搜索节点或任务计划。API 镜像与唯一 worker 的独立 venv 必须协调切换；旧 venv 不升级、不复用，新 venv 用 `python3 -m venv --copies` 创建。当前 FastAPI 的原生遥测要求 `opentelemetry-api<1.46`，全新安装须通过实际 HTTP 门禁，不能只检查导入或版本号。

最终资源名由 `web/scripts/build.mjs` 对最终字节 SHA-256 计算，不能采用 Vite 内部 hash 或手工重命名。当前 10 资源，构建限定 8–12，API 与 Hub 的 32 资源上限不变。相对 `admin-assets/` 保留 `/services/vod/` 前缀；反代必须转发合法 hash 文件、Bearer header、同源播放与安全响应头。先核对实际代理基线，再应用经过审阅的适配，不开放通用源码/文件代理。

V2 保留 5 组、11 路由、3 个兼容别名、`#tasks/<run-id>` 和稳定控件 ID。管理 token 仅留内存，刷新后重连；退出/重连中止旧请求，未保存设置离开会确认。影院未完成任务只在当前浏览器会话内恢复完整作品/job，上下文不是持久凭据或新业务数据库；网页试播仅使用同源 `/play`。

SQLite schema 仍为 3，不进行因前端重构而追加的迁移。保留私密工作台设置、冻结预检、payload/events、skip/people 未知收据和原识别记忆。集成、任务、通知、记忆继续各自 revision；冲突不会覆盖用户输入。Sources GET 新增 snapshot fingerprint revision，V2 PUT 提交并由服务端原子 CAS；旧客户端省略 revision 仍兼容，磁盘 JSON 仍 `{version,nodes}`。

通知 Bot token 仍只写，保存成功清空新输入；旧已保存 token 不回显。429 按 Retry-After 提示等待，不自动重发。其他 AI/Jellyfin/账号文件来源、禁用默认值和独立心愿单配置保持原约定。所有新写 opt-in 均不因升级、打开页面或人工单次执行自动启用。

发行前分别完成源码、前端确定性、wheel/sdist 仓库外非 editable 安装、真实 API/独立 worker、受限容器和代理核验。One 合成预览不是生产切换；真实云保存、通知接收、自然计划执行和用户设备播放仍分别验收。完成状态见[验收](web-ui-acceptance.md)，功能保护见[能力覆盖](workbench-coverage.md)与[偏好](workbench-preferences.md)。
