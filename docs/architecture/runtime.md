# 运行配置、维护与部署

[系统架构](../architecture.md) / 运行配置、维护与部署

## 搜索与运行时配置集成

搜索配置采用版本化 JSON：管理接口读取同时返回快照 fingerprint 作为 `revision`；WebUI 保存携带该 `revision`，在进程内 `RLock` 和配置旁 `search.json.lock` 的跨进程 `flock` 内重读、执行 CAS 与原子替换，冲突返回 `409`。旧客户端省略 `revision` 仍保持兼容，磁盘文档始终为 `{version,nodes}`。新部署可通过 `VOD_DEFAULT_PANSOU_URL` 在首次启动缺失配置文件时自动写入默认 PanSou 节点。每个搜索请求固定使用同一不可变快照；无效配置文件不会破坏当前内存中的上一有效快照。内置 Spider 以 `init/searchContent/detailContent` 为必需搜索生命周期，并提供可选首页、分类、播放候选、动作和本地搜索接口；仅选择仓库中白名单 Python 适配器，配置不携带代码，也不加载站点 Jar/脚本。独立 DSL 仅解析受限声明式规则，不执行站点代码。另允许管理员接入可信 Python 搜索插件（`quark_vod.search` + `VOD_SEARCH_PLUGINS` 白名单）。协议细节见[搜索插件与存储边界](../domains/plugins.md)。

首次部署可用 `/api/setup/admin-token` 初始化管理令牌。环境已有令牌或已存在初始化文件时拒绝再次设置。管理接口对已配置实例返回 409，保留已有环境令牌的长度约定。仅接受 16–256 个可见 ASCII 字符，校验通过后独占发布。运行设置由 `runtime_document.py` 校验持久格式和更新载荷，`runtime_settings.py` 在锁内复核 revision、合并只写字段并应用配置。缺失时使用环境默认值。文件存在但不可信、过大或不合法时，启动和显式重载失败，运行设置管理读取返回受控错误。

`application/connections.py` 管理 `/api/admin/runtime-settings` 的公开投影、显式连通性检查和客户端刷新。PUT 返回本次提交的修订及公开字段，之后的并发写不会改变该响应对应的设置。OpenList、TMDB、Jellyfin、AI 和 OAuth 凭据只写。TMDB 配置检测仍支持显式 `TMDB_API_KEY[_FILE]` 和 `VOD_HOST_TMDB_XML`。STRM 在调用 `pending_prefix()` 时取当前基址。进程仍持有可变配置和播放客户端，跨请求读取多项配置没有快照隔离。

四个新增网盘通过 `/api/admin/drives` 读取、按修订单盘更新和只读检测。一次账号操作固定一份提供方目录。`engine/drives/drive_settings.py` 负责注册、有效配置和路径冲突，`infrastructure/config/drive_accounts.py` 负责 schema 1、默认值和文件 CAS。默认关闭，每盘一个账号。环境字段使用 `VOD_DRIVE_<ID>_<FIELD>[_FILE]`，保存值优先。凭据留空保留，显式清除才移除。修订冲突返回 409，损坏或权限异常停止执行。

阿里使用消费级原生 refresh token 和设备签名，不混用 Open OAuth。真实账号核验后，只有私密配置仍保存同一旧 refresh token 时才 CAS 写入轮换值，不增加公开 revision、不覆盖管理员新值；存活进程可接续同一稳定配置的轮换值。环境或外部 `_FILE` 只读来源不会自动写回或创建私密配置，运维须更新来源并协调重启；上游多进程同时换旧 token 的许可不能由本地 CAS 保证。115 自有文件使用官方 Open API，分享使用同账号网页 Cookie；天翼和百度使用显式网页 Cookie。协议和授权限制见各 [provider 文档](../domains/multi-drive.md#当前适配范围)。

OpenList API 响应限制在 8 MiB 以内，并发鉴权失效共享单次串行 Token 刷新并禁用危险重定向；搜索缓存对完整非空结果保留 30 分钟，空/不完整结果保留 45 秒，并限频清理过期 `ps4_*.json` 临时缓存。

AI、Jellyfin 与带管理 Bearer 的内部 API 客户端统一通过 `api_http.urlopen` 发出请求，连接检测也使用此入口。所有 30x 均拒绝，不转发凭据、不改写 POST 为 GET；反代须直接配置最终 API 地址。连接检测仅接受有界 JSON 对象及必需的 Jellyfin Id/Version、非空模型 id 列表，错误页或空模型列表不记可用。媒体下载继续使用其独立的受限下载协议。

## 安全与受控维护

`/health` 和首次初始化的 `/api/setup/*` 可用于查看启动状态与完成配置。`/api/admin/*`、`/stats`、`/capability` 和 `/preheat` 需要管理授权。浏览器登录、服务端吊销、Cookie 作用域和来源检查见[安全说明](../../SECURITY.md)。

破坏性维护默认禁用，启用同时要求启用 Jellyfin 保护核验，执行前获取互斥维护锁并核对 Jellyfin 会话、收藏、未完播、显式置顶、6 小时播放宽限期及未决 `save_intent`；无法确认即阻断。OpenList 完整目录响应须包含有效 `total/content`，总数一致、名字唯一、字段有效且不超过 10,000 条；损坏或截断不当作空目录。配额统计完整递归至多 4 层/10,000 项，按最久未访问顺序只淘汰精确 done 路径、持久大小一致、owner 有效且删除前复核仍为同大小文件的叶节点。未知兄弟文件和目录不删除，释放量只累计后端确认删除的叶大小。账号 85%/70%、点播 200 GiB 底线及保留至少 70% 的保护继续适用。到期队列若指向目录，必须证明完整叶清单恰好等于全部受影响登记对象；错配短剧只移除其登记文件。`cleanup --enforce-quota` 默认不动到期队列，除非显式附加 `--with-expiry`。

[verified_delete.py](../../apps/server/src/quark_vod/engine/transfer/verified_delete.py) 为转存、换源、播放修复和清理共用的核验入口。它在调用方持有的租约下核对远端引用、归属、对象身份和精确叶节点。恢复 STRM 时与片库共用 [NFO 读取器](../../apps/server/src/quark_vod/infrastructure/library/work_metadata.py)。调用方决定保护策略并提交账本，远端删除未获确认时保留原记录。

`workers/cleanup/cleanup.py` 的 `_delete_registered` 统一配额、到期和错配清理。还原 STRM 为 pending 后再次读取保护、引用、队列和目录，逐条复核原行、入口和目标证据。后端明确成功后才在事务内标记 `cleaned` 并结束活动队列。

工作台和孤儿图片任务共用 [metadata_cleanup.py](../../apps/server/src/quark_vod/infrastructure/library/metadata_cleanup.py) 的引用解析、外部根映射和完整目录预检。旧 worker 路径指向同一模块。任务删除前重读引用并复核数据库版本和文件身份，工作台另按冻结清单逐项核对。引用样本不足、数据库不可读、路径无法映射、库内引用文件缺失或遍历遇错均停止删除。详情见[迁移指南](../user/unified-migration.md)与[工作台维护操作](../web/workbench-operations.md)。

工作台向媒体操作传入保护检查，在维护锁、作品锁与操作锁内复核预览后执行。夜间阶段由 `workbench_child` 注入加载函数，通过维护锁内的预览复核后才加载。离线 `locks prune` 由 [lock_maintenance.py](../../apps/server/src/quark_vod/infrastructure/database/lock_maintenance.py) 读取保留锁清单，运行时获取租约无需加载调度设置。

工作台设置的版本校验、持久化和任务快照由 [基础设施配置](../../apps/server/src/quark_vod/infrastructure/config/workbench_settings.py)统一处理。管理端在应用层生成可公开的设置视图。worker 启动子进程时传入冻结快照，RSS、豆瓣和心愿单从中读取生效值。工作台保存和豆瓣同步共用 `infrastructure/config/douban_feed.py` 校验公开订阅地址。

`integrations/hometheater/skip_manager.py` 负责片段读写与扫描，`aniskip.py` 只查询映射和时间区间，`sync_aniskip.py` 保留命令行入口。

## 通知设置

`infrastructure/logging/operational_events.py` 直接调用同目录的 `notifier.py`，无需启动时注册。应用原有导入路径指向同一发送模块。队列占满、提交异常和投递失败只记录固定事件名，日志不写入上游响应、凭据或地址。

认证后的管理台「通知」页可将 Telegram Bot 凭据与观看提醒开关原子保存在共享数据目录的私密 `0600` 文件中；环境变量在首次网页保存前作为回退，一旦保存损坏即停止投递而非静默回退旧凭据。管理接口绝不回显 Bot token，测试消息带持久冷却限流，见[通知设置](../user/notification-settings.md)。

## 容器与元数据边界

源码编排和发行编排均使用 `python -IB -m quark_vod.init_volumes`。此入口与正式 4.0.0 镜像兼容。当前源码的[兼容入口](../../apps/server/src/quark_vod/init_volumes.py)和 `quark_vod.infrastructure.database.init_volumes` 调用[同一份初始化逻辑](../../apps/server/src/quark_vod/infrastructure/database/init_volumes.py)。初始化容器上限为 48 MiB、8 个进程。

全家桶由 `deploy/compose/compose.all-in-one.yml` 统一指定 API、Worker 和一次性 `init-volumes` 的镜像。初始化在无网络、只读根且仅保留 CHOWN 能力的短生命周期容器中进行。它只挂载 OpenList 和影院卷，先检查两个根目录，再把空的 root 所有目录分别交给 UID 1001 和 10001。已属于正确用户的目录保持原样。拒绝符号链接、非空且属主异常的卷以及权限不足的目录。OpenList 和 Jellyfin 等待初始化完成，API 等待 OpenList 健康，Worker 等待 API 健康。

`VOD_OPENLIST_INTERNAL_DOWNLOADS` 默认关闭，全家桶默认开启。公开播放链接仍按 `OPENLIST_PUBLIC` 生成。服务端读取时，`download_http` 校验公开下载前缀，仅对匹配的 `/d/` 读请求替换为同实例的 `OPENLIST_API` 前缀，再次校验目的地址，保留路径、查询和 Range 请求头。该开关参与媒体缓存版本。详见[网络配置](../quickstart.md#局域网与容器内下载)。

CLI 默认启动单进程 Uvicorn。公开容器默认以非 root UID `10001`、只读根文件系统、独立 `/data` 持久卷、32 MiB `/tmp` tmpfs、丢弃全部 Linux capabilities、`no-new-privileges`、256 MiB 内存与 128 进程上限运行，详见[安装、配置与运维](../quickstart.md)。

孤立元数据与图片清理默认关闭：只有当 `JELLYFIN_METADATA_LIBRARY_DIR` 与 `JELLYFIN_METADATA_LIBRARY_PREFIX` 同时显式配置，且所有额外本地图片目录均在 `JELLYFIN_METADATA_EXTERNAL_ROOTS` 中声明为互不相交、真实解析不逃逸的普通文件路径后方可执行；遇到未知命名空间、权限错误或悬空逃逸符号链接一律 Fail-Closed 终止。
