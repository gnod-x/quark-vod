# Architecture

Quark-VOD provides a single-worker FastAPI service for discovering Quark shares,
saving selected media, and resolving playback. An optional independent automation
worker executes packaged cinema/library and Web workbench tasks with a shared
queue and at most two execution slots; it is not started by the API. Search providers are configurable;
Quark authorization and save-task handling remain part of the core. OpenList is
the current adapter for remote storage and playback URLs.

```mermaid
flowchart LR
    Client --> API[FastAPI]
    API --> Search[Search registry snapshot]
    Search --> HTML[HTML provider]
    Search --> JSON[JSON provider]
    Search --> TG[Telegram Web Preview]
    Search --> PanSou[Optional PanSou sidecar]
    Search --> Trusted[Allowlisted Python providers]
    API --> Resolve[Playback coordinator]
    Resolve --> State[SQLite state]
    Resolve --> Transfer[Quark transfer]
    Transfer --> Quark[Quark share and task APIs]
    Transfer --> Store[RemoteStore]
    Store --> OpenList[OpenList adapter]
    Resolve --> Ready[Readiness check]
    Ready --> OpenList
    Resolve --> STRM[Existing STRM mapping]
    STRM --> Jellyfin[Optional Jellyfin]
    Resolve --> Range[Bounded MP4 Range path]
    Range --> OpenList
```

## Transfer and storage

Search returns share candidates. Before saving, the core checks work identity and
selects a matching file; a larger file or a quality label cannot override a
conflicting title, year, season, or episode. Quark share parsing, account
authorization, official save requests, and task polling stay in
`QuarkTransfer`.

Episode basenames in an unknown Latin translation may inherit an exact work
label from their enumerated parent directory only after season, episode, year,
and technical suffix checks. Generic release-group suffixes are allowed, while
explicit conflicting cut/edition labels such as Director's Cut, Theatrical,
Extended, Unrated and mismatched numbered Version/Part labels remain identity
conflicts. Technical Remastered and compatible Part labels do not alone reject
an otherwise exact episode. Deterministic `episode_rules` is shared by parsing
and file selection; dates require exact local aired metadata rather than a guessed
episode number. The checks
apply before release-group removal and also preserve known title/version
conflicts; a release-group prefix alone is not an edition label.

The service records a save intent before submitting an uncertain remote write.
If a request times out or the process restarts, the next attempt checks the
recorded target and task ID before it can submit another save. Before renaming a
confirmed saved file, it also persists the stable Quark file ID, so recovery
can locate that exact file after a rename even if the process stops before
committing completion. Completion and its expiry queue entry share one
SQLite transaction. A completed save
is recorded separately from playback readiness and Jellyfin activation.
The management reset endpoint returns HTTP 409 while a save intent remains
unresolved and preserves its recovery state and playback entry. Resume the
original transfer flow to resolve the persisted task before resetting; a reset
is available once the intent is terminal and its recovery fields are clear.

`RemoteStore` is intentionally small. Its four operations are `mkdir`,
`direct_url`, `refresh_path_tree`, and `remove`. Directory creation and deletion
use the configured write-mount namespace; direct URLs and refreshes use the
playback-mount namespace. A rejected create or delete stops the lifecycle.
Refresh is advisory and does not prove that a file exists. The current adapter
wraps OpenList. This boundary does not make other cloud drives interchangeable:
Quark account access, share inspection, and save tasks are still Quark-specific.

Playback requests are coalesced by the exact episode/variant key. A request
that must save a new source then takes a shared work lock for the canonical
category, title, season, and variant, so different episodes in one season do
not overlap mount, registration, or activation writes. Reads of an already
saved and verified media object finish before that save lock and therefore do
not wait behind another episode's transfer.

## State and coordination

SQLite stores transfer state, save-task recovery data, STRM mappings, playback
access, and cleanup work. The legacy `plays` statistic is an access-session
count, also exposed as `playback_access_sessions`; it does not prove watch time
or completion. Expiry cleanup also relies on Jellyfin progress, never on an
uncompleted access-session record. Each request refreshes retention, but repeated Range requests for
the same transfer count only once until there has been a 30-minute access gap.
Existing historical events are retained. Automatic preheat/import/play markers
cannot overwrite an existing explicit pin. State-write failures propagate and
log only the operation and exception type, without media or credential values.
SQLite uses WAL mode. The state database can be
configured independently; cross-process lock files live under
`VOD_DATA_DIR/locks`, and the optional media-library root has its own
`VOD_CINEMA2_DIR` setting.

`app/quark_vod/db.py` owns the monotonic schema version in SQLite
`PRAGMA user_version`. Schema version 2 adds the nullable save_file_fid
recovery field to existing databases without changing version-1 migration SQL.
The 3.1 development candidate adds migration 3: variant-qualified transfers,
audits and STRM mappings; staging, airing-calendar, notification and wishlist
state; and `replacement_commits` receipts. The released migration-2 SQL is
unchanged. Default variants retain their existing IDs, references and paths.
A version-0 database from the supported legacy schema is
checked with SQLite `quick_check` and upgraded transactionally during application
startup, before stale-transfer cleanup or background work begins. Startup
validates the required tables and columns; a failed integrity check or incomplete
migration aborts startup and rolls back its transaction. Already-current
databases do not incur the integrity scan on routine startup. A database from a
newer schema version is rejected without application schema or data changes. The
service does not perform automatic downgrades or create backups; operators must
make and verify an SQLite online backup before upgrading. Restoring an older
database is an explicit recovery decision because it discards state written after
that backup.

The supported service topology is one process and one ASGI worker. Resolver
reservations, semaphores, and caches are process-local; they are not a distributed
job queue. Packaged integration jobs and other host-side jobs sharing a library must use
the data directory's lock files so maintenance cannot race playback or another
maintenance run. The independent automation queue is described in
[automation](automation.md); cinema and code ownership are described in
[unified architecture](unified-cinema.md).
Upgrades are single-writer operations, not rolling deployments: stop every old
service process and host-side state writer before starting a new version. Startup
locking serializes schema initialization, but it cannot prevent an already-running
older binary from continuing to write after a migration. Schema changes that need
overlap require an explicitly staged, backward-compatible migration.

## Source replacement

Replacement runs under the maintenance lease and exact Work/variant lock.
It validates the selected share file, creates an independent candidate row,
and durably records an intent plus the previous STRM contents. The previous
done row and audit remain authoritative until the new file is saved and ready,
all exact mapped STRMs are activated and read back, and a single SQLite
transaction publishes the candidate, audit, old-share ban and unique commit
receipt. Sharing a URL is not proof that this particular replacement committed.

Before commit, failures restore this attempt’s STRM snapshot and preserve the
previous cloud file. Ambiguous saves resume the same candidate instead of
submitting again. After commit, cleanup only removes the exact old leaf when
the active entry still belongs to the candidate and no shared reference exists.
`cleanup_pending=true` means the new source is ready but old-file cleanup
requires retry; it never means permission to delete the parent slot or recycle
bin. See [transfer recovery](transfer-evolution.md).

## Playback modes

Without Jellyfin integration, a successful resolution returns a verified media
URL and does not create or modify STRM files. With Jellyfin enabled, the work
must map to an existing, identity-matched STRM file. The STRM contains a stable
`/play` route that resolves the saved object again instead of retaining a
short-lived signed media URL.

MP4 playback can use the `/media` Range path. It reads 512 KiB blocks, retains at
most 24 MiB in the process cache for five minutes, and permits four simultaneous
upstream block reads. The HTTP layer admits at most 32 concurrent streams across /media and
/clean, and releases capacity on HEAD, failures, and client disconnects.
/health runs asynchronously and does not need a synchronous worker token.
It does not download or cache an entire movie. A source identity/version change
prevents blocks from a previous saved object being reused.

## Search and integrations

Search configuration is versioned JSON. Administrative reads additionally expose a snapshot fingerprint revision; V2 writes compare it under the registry RLock before atomic replacement and return 409 on conflict. Legacy writes without revision remain compatible and the on-disk document remains `{version,nodes}`. Each request uses one immutable
registry snapshot; a valid replacement affects later requests, and an invalid
replacement keeps the last valid snapshot. Python provider code is trusted code
and must be explicitly allowlisted. Installing provider code is separate from
reloading JSON configuration. See [Search plugins](plugins.md) for the schema,
provider contract, limits, and reload behavior.

OpenList API responses are bounded to 8 MiB; oversized, malformed, or failed
responses remain errors and are not treated as empty directories. Concurrent
requests rejected with the same token share one serialized login refresh, then
retry once with the current token. API login and upload requests reject redirects
instead of forwarding credentials or changing write semantics. Error messages
omit server response bodies.

Search results retain their existing TTL (30 minutes for complete nonempty
results, 45 seconds for partial or empty results). Expired disk hits are removed
immediately. Writes also sweep regular `ps4_*.json` files older than the maximum
TTL at most once per minute, preserving unrelated files and symlinks.

Saving a new item requires Quark credentials and a reachable OpenList. Resolving
an item already saved in service state requires that state and an OpenList address
reachable by both the service process and the player; it does not require another
Quark save request. Search requires an enabled, reachable provider. The API can
start without these account credentials or providers. Jellyfin, startup scans,
self-healing, and write probes are optional integrations controlled by explicit
settings. A health response only proves that the HTTP service is responding.

## Security and maintenance

`/health` is public. Administrative APIs, `/stats`, `/capability`, and
`/preheat` require a configured Bearer token. Playback routes are intended for a
trusted network and are not a user authentication system; deployments exposed
outside that boundary need a restricted network or an authenticated proxy. See
[Security](../SECURITY.md).

Destructive maintenance is disabled by default. Enabling it also requires the
Jellyfin protection integration. Maintenance takes an exclusive shared lock,
checks the Jellyfin session and protection state, and stops when those checks
are missing or uncertain. Incomplete remote enumeration is not deletion
evidence. STRM restoration must succeed before remote deletion, and failed
deletions retain retry state.

Quota retention protects Jellyfin favorites, items with unfinished playback
progress, and explicit user pins. Completed watch history and temporary
preheat/import markers are not permanent pins. A playback access in the last
six hours receives a temporary grace period; other eligible title directories
are considered least-recently-used first, using `playback_access` timestamps
and falling back to legacy `plays` timestamps. Never-accessed items sort first,
with larger directories first when access times tie. The complete directory inventory validates leaf names, types and nonnegative
byte counts; malformed entries stop eviction. Any overlapping unfinished save
intent or non-done reference preserves the directory, including references from
a different title, year or category. An intent without a resolvable target stops
all cloud deletion entirely. Unresolved-path checks are shared by quota, expiry
and mismatched-package cleanup. The LRU ranking applies to
quota eviction; other cleanup jobs keep their own protection checks.

Startup STRM registration collects a complete library snapshot before writing,
then commits the mapping batch once. It removes only mappings to confirmed
missing files under the same available root; enumeration errors preserve the
old mapping state. Search ranking remains deterministic and share-based: unused
CMS playback helpers and the unconnected AI title-review module have been
removed. AI filename parsing is still opt-in, and reasoning_effort is sent
only when AI_PARSE_REASONING_EFFORT is explicitly nonempty.

The command cleanup --enforce-quota retains its quota/mismatch-only scope.
Operators who also want the expiry queue drained must add --with-expiry;
this is an explicit schedule change. Image cleanup remains separate and
requires its configured metadata roots and a completed library scan.

## Notification settings

The authenticated admin page stores Telegram credentials and the P2 preference
in a private, atomically replaced file under the shared data directory. Runtime
delivery reloads this file for each event; environment configuration remains the
fallback until the first save. The management API returns credential presence,
never the bot token. Explicit test delivery uses a fixed Telegram endpoint and
message with a persistent cooldown. Invalid private state stops delivery instead
of falling back to potentially disabled credentials. Other transports retain
their configuration, and all P2 delivery follows the effective viewing setting.
See [notification settings](notification-settings.md) for the API and precedence.

## Deployment

The CLI starts one Uvicorn worker. The public Compose service runs as UID 10001
with a read-only root filesystem, a persistent `/data` volume, and a 32 MiB
`/tmp` tmpfs. It drops all Linux capabilities, enables `no-new-privileges`, and
limits the container to 256 MiB of memory and 128 processes. These defaults are
part of the supported deployment model; see [Installation and operations](quickstart.md).


Orphan Jellyfin metadata pruning is a separate opt-in: configure both
`JELLYFIN_METADATA_LIBRARY_DIR` (the mounted local library directory) and
`JELLYFIN_METADATA_LIBRARY_PREFIX` (the absolute library prefix stored in
Jellyfin image paths). No host layout is assumed. The full image-reference table
is read; remote HTTP(S) images are unrelated to local files, while an unmapped
local path stops the operation. The existing complete-tree, reference-count,
permission and changed-file checks still apply.


### Explicit image reference namespaces

Destructive metadata maintenance requires JELLYFIN_METADATA_LIBRARY_DIR and
JELLYFIN_METADATA_LIBRARY_PREFIX. Both default to empty. Additional local image
namespaces have no implicit host mapping. Operators may explicitly set
JELLYFIN_METADATA_EXTERNAL_ROOTS to a JSON array such as:

    [{"prefix":"/metadata/actors","root":"/srv/images/actors"}]

The default is [] (no exclusions). Each prefix and root must be an absolute,
normalized non-root path. Database prefixes and resolved local roots must be
pairwise disjoint, including the configured library mapping. Unknown fields,
duplicate or overlapping mappings, missing roots, permission/resolve errors and
parent traversal stop cleanup. Every excluded local reference must resolve
strictly inside its declared external root and outside the library. Existing
objects must be regular files; missing external images are allowed only after
that boundary is proven, including resolution of existing symlinks and parents. Symlinks escaping that root are rejected. Configuration does not
grant filesystem permissions or mount directories; operators must verify the
database paths, actual mounts and file visibility for the executing process.
Unknown namespaces remain fail-closed. No provider-specific People/Studio paths
are built in. Remote HTTP(S) image references retain their existing handling.

## 同源 WebUI V2（3.4.0a1）

`web/src/` 为唯一前端源码。Vite 8 构建 Preact/TypeScript strict 组件；5 组 11 页按组懒加载，旧命令式页面不再作为运行路径。共享 core 管理唯一 HTTP、会话 epoch、per-key 请求序列、AbortController 与格式化；Signals 管理内存会话、主题、路由、确认框、反馈和后台任务，页面使用统一 scope/dirty hooks。

`web/scripts/build.mjs` 对 Vite 中间产物拓扑排序，先重写依赖，再以最终文件字节 SHA-256 前 12 位命名。当前生成 10 个资源（9 JS、1 CSS），构建限定 8–12，API/Hub 白名单上限仍为 32。静态及反引号动态 import 都必须闭合到 manifest；`--check` 无写入逐字节核对，不接受未 hash 原资源名。HTML 只使用相对 `admin-assets/`，保留静态版本锚点，拒绝内联脚本和样式。Node 仅为构建/测试依赖，运行态仍是 Python 静态响应。

管理接口统一 Bearer；token 仅存页面内存，连接提交即清空，不写 URL、Cookie、浏览器存储或 DOM 属性。退出/重连中止旧请求，旧 401 不影响新会话。原有路由、兼容别名和任务深链保留，前进/后退比较完整 tab/runId。dirty 路由守卫使用原生 Dialog，支持取消/Escape/焦点回退。

影院分片库与作品详情；选作品/季集/版本清理旧片源和播放器，海报失败有文字占位。未完成任务跨页恢复完整作品与任务上下文，登出后不恢复旧会话任务；试播只允许同源 `/play` 并保留反代 BASE。任务中心记录独立显示只读 `operation_title` 和安全 `scope_summary`，有活动任务且页面可见时轻量轮询；这两个字段不写回运行存储，不包含路径或 URL。

能力目录保留四维真实状态，并显式返回 `domain` 与 `scope_mode`，前端不靠正则猜测。维护只接受服务端登记作品或全局 scope；范围/参数变化作废预检，执行仍提交冻结 `preview_id`、revision、幂等 key，复用原共享 worker 队列。外部库只读 WAL-aware 访问、原 library/work 锁、观看/收藏保护、原子元数据写入和未知 intent 阻断均保留；没有任意命令/路径/URL 执行器或直接 Jellyfin SQL writer。

集成、任务、通知和识别记忆保持独立 revision。Sources 的 revision 为 snapshot fingerprint：GET 返回、V2 PUT 提交，在注册表 RLock 内比较并原子替换；409 保留编辑输入。旧省略 revision 的调用仍兼容，磁盘配置仍 `{version,nodes}`。该 CAS 不改变媒体锁、队列或 SQLite schema。通知 token 只写，成功保存清空新输入；测试 429 保留 Retry-After，不自动重试。

工作台设置与识别记忆文件独立于 SQLite schema，schema 保持 3；记忆编辑只影响未来识别。`auto_sync` 永久退役，人工单次运行不启用计划。实现细节见[前端开发](../web/README.md)、[统一职责](unified-cinema.md)、[能力覆盖](workbench-coverage.md)、[维护操作](workbench-operations.md)和[偏好](workbench-preferences.md)。隔离、发行包、容器、实际代理和设备播放各自验证，不能以 UI 或 fixture 成功推断部署完成。
