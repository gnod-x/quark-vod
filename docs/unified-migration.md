# Migrating existing hometheater installations

This change supplies the 3.4.0a1 Web workbench. It does not automatically alter
an existing host, cron table, Docker Compose project, media library or account.
Validate the candidate in an isolated environment before a production switch.

## Prepare

1. Inventory the actual API package, image, host scripts, runtime environment,
   scheduled jobs, wrapper mount and writable directories.
2. Stop every old writer before any state-schema upgrade. Make and verify an
   SQLite online backup, keeping the full WAL-aware database directory available.
   The 3.3 workbench keeps state schema 3; upgrading from schema 2 still requires migration 3.
3. Install the same candidate version for the API and worker. Provide an explicit
   environment file or environment variables. Do not copy credentials into source,
   public examples or build contexts.
4. Map the existing data, library and Jellyfin paths explicitly. Preserve owners,
   ACLs, resource limits, playback URLs and player-visible paths.

## Configuration

The API and worker both accept `--env /absolute/private.env` and
`--data-dir /absolute/runtime`. Paths and existing core configuration still come
from the deployment environment; page settings own task schedules and AI routing.
Run recovery commands in the worker's original PID namespace. A host CLI cannot
infer that a Docker task has stopped merely because it cannot see its PID.

Useful integration settings include:

| Variable | Purpose |
| --- | --- |
| `VOD_DATA_DIR`, `VOD_LOG_DIR`, `VOD_CINEMA2_DIR` | Existing state, log and STRM locations |
| `VOD_JELLYFIN_ENABLED`, `JELLYFIN2_API_BASE`, `JELLYFIN2_KEY_FILE`, `JELLYFIN2_DB` | Optional point-of-play library and protection integration |
| `VOD_JELLYFIN_PUBLIC_URL` | Browser-reachable Jellyfin base URL for deep links |
| `TMDB_API_KEY` or `TMDB_API_KEY_FILE` | Metadata discovery credential |
| `OPENAI_API_KEY_FILE` | AI endpoint credential; the page never accepts this secret |
| `VOD_HOST_TRADITIONAL_ENABLED` | Legacy compatibility setting; keep false. Web/worker auto_sync is retired |
| `VOD_HOST_SOURCE_DIR`, `VOD_HOST_VIDEO_ROOT` | Explicit, narrowly mounted source roots for reviewed host adapters |
| `VOD_HOST_JELLYFIN_CONFIG`, `VOD_HOST_JELLYFIN_DB`, `VOD_HOST_JELLYFIN_API` | Legacy source compatibility only; do not restore the retired instance |
| `VOD_HOST_JELLYFIN2_CONFIG`, `VOD_HOST_JELLYFIN2_LOG_DIR`, `VOD_HOST_JELLYFIN2_METADATA_DIR` | Explicit point-of-play host paths |
| `VOD_API_BASE` | API endpoint reachable from the worker; Compose uses `http://quark-vod:8099` |
| `VOD_HOST_RSS_URL` | Explicit recommendation RSS feed; empty means unavailable |
| `VOD_HOST_FFMPEG_BINARY`, `VOD_HOST_FFPROBE_BINARY` | Host task tools, resolved in the task runtime; default `ffmpeg`/`ffprobe` |
| `VOD_HOST_RSS_OUTPUT_DIR` | Writable recommendation output, separate from installed UI resources |

Consult `integrations/hometheater/paths.py` for the authoritative optional path
settings. A container cannot use a host path merely because the path exists on
the host: mount it into the correct container namespace. Files referenced by credential
`*_FILE` variables must be mounted read-only and readable in both services.
The optional Compose profile supplies a worker, not the library mounts and host
tools required by every task. Configure reachable OpenList/Jellyfin endpoints,
share writable STRM/metadata roots, and expose the full external SQLite directory
including its WAL files read-only. Never mount the Docker
socket merely to make an optional host tool available; run that integration on
the host with explicit tooling when necessary.

## Cut over

Keep all new tasks disabled while validating the page and configuration.
Preserve paused schedules, especially ai_night_worker. Do not translate or enable
retired auto_sync. Explicit manual_run executes once without enabling a schedule;
review each remaining old cron before any separately approved scheduling cutover. Use exactly one scheduler owner per
data directory. Use the persistent `quark-vod jobs worker --execute` for scheduled
and web-queued work. `worker --once` is for isolated checks: it holds the worker
lock while consuming one task, so a long task would block later cron invocations
from checking their schedules. Do not use a minute cron loop around `--once`.

Preserve useful checkpoints, the existing core state, AI cache and explicit skip
rules through their configured data paths. Install wrapper source with
`python -m quark_vod.integrations.jellyfin --output /path/to/wrappers`, then mount
that directory into Jellyfin and set the encoder path. Third-party FFmpeg, jq,
curl and timeout must be installed separately in the Jellyfin runtime.
The wrapper's `FFMPEG_BINARY` and `FFPROBE_BINARY` select those upstream binaries;
`FFPROBE_JQ` and `VOD_CURL_BINARY` select jq and curl. Set these in Jellyfin's
runtime, separately from the worker's `VOD_HOST_*` probe/tool settings.

Validate configuration reload, queue execution, lock conflicts, process shutdown,
existing STRM playback and one controlled new save. Natural timer execution,
complete media decoding, notifications and actual client playback are separate
acceptance steps. Do not infer them from fixture tests.

## Roll back

Stop the new worker before returning to old scripts or schedules. Restore only
the affected code, image, wrapper and scheduler configuration. Retain the current
state and later user activity. An old complete database must not overwrite saves,
watch history or notification settings made after the backup. Review version and
schema compatibility before restoring a database.

## WebUI V2 资源与设置迁移

3.4.0a1 将前端权威实现改为 Vite 8 + Preact + TypeScript strict，生产仍由 Python API 提供同源静态资源。部署不需要 Node/npm；源码开发和 CI 先 `cd web && npm ci`，再运行 `make web-typecheck web-test web-build web-check` 和格式门禁。不能部署未经构建的 TSX，也不能只拷 HTML 丢失其 manifest 资源。

最终资源名由 `web/scripts/build.mjs` 对最终字节 SHA-256 计算，不能采用 Vite 内部 hash 或手工重命名。当前 10 资源，构建限定 8–12，API 与 Hub 的 32 资源上限不变。相对 `admin-assets/` 保留 `/services/vod/` 前缀；反代必须转发合法 hash 文件、Bearer header、同源播放与安全响应头。先核对实际代理基线，再应用经过审阅的适配，不开放通用源码/文件代理。

V2 保留 5 组、11 路由、3 个兼容别名、`#tasks/<run-id>` 和稳定控件 ID。管理 token 仅留内存，刷新后重连；退出/重连中止旧请求，未保存设置离开会确认。影院未完成任务只在当前浏览器会话内恢复完整作品/job，上下文不是持久凭据或新业务数据库；网页试播仅使用同源 `/play`。

SQLite schema 仍为 3，不进行因前端重构而追加的迁移。保留私密工作台设置、冻结预检、payload/events、skip/people 未知收据和原识别记忆。集成、任务、通知、记忆继续各自 revision；冲突不会覆盖用户输入。Sources GET 新增 snapshot fingerprint revision，V2 PUT 提交并由服务端原子 CAS；旧客户端省略 revision 仍兼容，磁盘 JSON 仍 `{version,nodes}`。

通知 Bot token 仍只写，保存成功清空新输入；旧已保存 token 不回显。429 按 Retry-After 提示等待，不自动重发。其他 AI/Jellyfin/账号文件来源、禁用默认值和独立心愿单配置保持原约定。所有新写 opt-in 均不因升级、打开页面或人工单次执行自动启用。

发行前分别完成源码、前端确定性、wheel/sdist 仓库外非 editable 安装、真实 API/独立 worker、受限容器和代理核验。One 合成预览不是生产切换；真实云保存、通知接收、自然计划执行和用户设备播放仍分别验收。完成状态见[验收](web-ui-acceptance.md)，功能保护见[能力覆盖](workbench-coverage.md)与[偏好](workbench-preferences.md)。
