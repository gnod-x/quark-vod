# Quark-VOD 开发契约

公开版 [4.0.0](docs/releases/4.0.0.md) 使用 SQLite schema 4、drive-runtime schema 2 和匹配器 4。公开发行与本机部署独立。前端沿用影院海报网格与无框管理列表，实测见[影院界面验收](docs/web-ui-acceptance.md#2026-12-25-登录与跨页点播)。

全家桶的 API、Worker 与卷初始化共用版本固定的镜像。初始化仅可处理两个命名卷的空根目录，已有非空目录属主不符时停止。API 与 Worker 以 UID 10001 运行。外部链接按播放器地址生成，全家桶内部读取复用配置的 OpenList API 前缀。变更须验证 `tests/e2e/verify_all_in_one.py` 的新装与重启，以及 `tests/e2e/verify_first_run_ui.py` 的首次使用流程。发行时核对两种架构的镜像和 Release 资源，详见[部署说明](docs/quickstart.md)。

现役版本包含[服务端退出](SECURITY.md)、[归属对账和锁维护](docs/transfer-recovery.md#夸克历史归属核查)、[播放分块开关](docs/architecture.md#播放模式)和[日更保护](docs/automation.md#本地淘汰和发现结果)。

## 4.0 开发入口

详见 [4.0 架构与验收](docs/refactor-4.0.md)。`apps/server/src/quark_vod/main.py` 只装配应用，路由按媒体、配置、运维、转存和影院分组。业务库 DDL、升级及校验由 `state_schema.py` 持有。`db.py` 管理连接、读取及其他业务事务。影院业务使用 `application/cinema/` 包。禁止不支持 schema 4 的版本连接现役库，回退到 3.7.0 须执行[恢复步骤](docs/unified-migration.md)。

## 服务私密状态

[私密文件与故障恢复](docs/architecture.md#私密文件与故障恢复)定义配置、身份绑定、撤销记录、任务文件和副作用日志的职责。文件操作统一走 `infrastructure/storage/private.py`，调用方负责稳定业务锁、格式上限、版本与状态转移。读取失败不得解释为初始状态。目录同步失败可能发生在发布之后，保留未决证据并在原锁内复核。配置和存储模块的所有项目导入限于这两个包，禁止反向调用业务模块或通过模块表改写其他模块。

管理接口只调用公开投影。联网检测、通知投递和播放客户端重置由应用层协调。驱动目录和账号文档分别由 `engine/drives/drive_settings.py` 与 `infrastructure/config/drive_accounts.py` 管理。相关改动运行 `test_private_architecture.py`、`test_private_state.py` 和对应业务回归。见 [Round 2 离线复验](docs/architecture-round-2.md)。

## 转存写入边界

`domain/identity.py` 定义作品键。`domain/transfer_state.py` 定义持久盘类型、保存意图、回读证据及状态前置条件。领域模块只依赖标准库和领域内代码。运行时对 `transfers`、`cleanup_queue` 和 `replacement_commits` 的写入统一由 `db.transfers()` 返回的 `TransferLedger` 持有。不得从 API、引擎、集成或 worker 直接写这三张表，也不提供任意字段更新入口。保留 schema 4 的退役触发器与唯一活动队列约束。

网盘能力、归属、代次、锁与入口回读由协调方验证。账本在 `BEGIN IMMEDIATE` 后核对完整快照，事务内不访问网盘。候选预留只允许写本地恢复日志。日志与 SQLite 提交之间中断时须核实候选和收据，缺失或矛盾时停止。见[转存账本](docs/architecture.md#转存账本)和[人工恢复](docs/transfer-recovery.md)。修改后运行 `test_transfer_architecture.py`、`test_transfer_ledger.py` 以及转存、换源、隔离恢复、重置和多盘清理回归。

## 综艺选期与追更

[分集剧照补全](docs/automation.md#分集剧照补全)由追更和日更共用。只读 Jellyfin 索引验证缺图，核对本地和 TMDB 季集身份后以不覆盖的方式创建剧照并定向验证。不得将补图计入新增集数、预热或转存。回归入口为 `apps/server/tests/test_episode_artwork.py`。

[综艺模式](docs/variety.md)按作品和季保留主键。搜索先核实季号，页面按期数和上下段组织内容，附加内容按订阅范围处理；网盘发现不会创建集号或触发转存。R6 支持可信片源提前补期：仅在看最新季、同季人工锁定且完整画像通过连续期数和日期节奏核验时，创建带 `qvprovisional` 的本地 pending STRM/NFO 与来源审计，零转存、零云写；正式分集出现后逐期复核身份、季集、版本和精确文件。TMDB 正式分集补录只回填缺失元数据，保留原 STRM、转存、远端路径和观看记录，冲突时停止。详见 [综艺选期与追更](docs/variety.md)。

## 4.0 本机部署与验收

2026-12-27 18:49（上海时间），本机 API 与唯一 worker 启用 [4.0.0-continuous-audit-20261227](../../releases/quark-vod/4.0.0-continuous-audit-20261227/SHA256SUMS)，8091 门户同步重启。应用回滚目标为 `4.0.0-review-repair-20261226`，须同时回退 API 与 worker，保留最新业务数据。宿主保留 `/etc/needrestart/conf.d/50-quark-vod.conf` 对 worker 的保护。

8099 直连与 8091 门户核对了 2,272 部片库的总数、分页及检索摘要，退出后 8 次凭据重放均返回 401。归属复检 83/83，实时搜索部分成功。详见[受控切换与线上验收](../hometheater/docs/quark-vod-4-deployment.md#2026-12-27-持续审查版受控切换)、[发行与恢复材料](../hometheater/docs/artifact-recovery.md#当前部署与验收)和[固定验收报告](../../.agent-context/verification/quark-vod-workbench/continuous-audit-latest/REPORT.md)。

## 职责与事实来源

Round 1 的范围、基线度量、跳过项和复验命令见[转存账本审计](docs/architecture-round-1.md)。

历史验证见[分页修复](docs/quark-inventory-metadata-fix.md)、[深度审计](docs/audit-recheck-20261212.md)、
[剩余问题修复](docs/remaining-audit-fixes-20261212.md)、[第二轮审计](docs/post-fix-audit-20261212.md)和[回归](docs/post-fix-audit-fixes-20261212.md)。
解析器 4 保留旧记录。版本 3 及更早的人工确认须重新预览确认。真实云写、设备播放和自然调度须分别验收。

包统一拥有点播协调、影院管理、可选 hometheater jobs、工作台与源码版 Jellyfin wrappers。每项能力只保留一个实现，不导入相邻 hometheater checkout，不恢复旧 `app/jobs` 镜像。旧宿主目录是部署，不是源码依赖。

修改相应契约前读取 `README.md`、`docs/architecture.md`、`docs/unified-cinema.md`、`docs/automation.md`、`docs/unified-migration.md`；前端另读 `apps/admin/README.md`、`PRODUCT.md` 与 `DESIGN.md`。源码与真实测试优先于历史验收描述。

## 前端

- `apps/admin/src/` 是唯一前端源码，所有业务页为声明式 Preact/TypeScript，strict 类型检查；使用现有 core/state/组件，不以旧 DOM 初始化器或 HTML 字符串包装迁移。
- Vite 8、Preact、Signals、TypeScript 与测试依赖仅用于构建/开发。API 直接提供已打包同源静态资源，不增加生产 Node 服务或 CDN。
- 唯一 HTTP 入口为 `core/http.ts`；页面使用 `usePageScope`，同 key 请求序列和卸载 AbortController 隔离迟到响应。会话 epoch 改变后旧响应及旧 401 不能影响新会话。
- 管理令牌仅在登录请求期间用于建立会话，也继续支持兼容的 Authorization 请求；不得将令牌写入浏览器存储、Cookie、URL、DOM 属性或日志，连接成功后立即从 JS 内存清除。管理页通过 HttpOnly、SameSite=Strict 会话 Cookie 保持登录，30 天无管理操作后过期，Cookie 认证的有副作用请求校验同源 Origin。通知 token 保持只写，配置 Cookie 提交立即清空，不能从服务端响应回填秘密。
- 3 组 11 个管理路由，加 `#cinema` 点播主视图；兼容别名与 `#tasks/<run-id>` 深链保留。dirty 表单通过统一路由守卫；读取 revision、保存与冲突保留输入是同一状态机，不能静默重读覆盖。
- 保留既有稳定控件 ID。表格、局部提示、确认框、报告、描述列表和标尺使用共享组件；危险确认写明对象、ID/范围、风险与具体动词。
- 只能由 `apps/admin/scripts/build.mjs` 生成 `static/admin*`。最终文件字节 SHA-256 前 12 位参与文件名，当前 10 个资源，构建限定 8–12；后端/Hub 32 资源白名单不放宽。相对 `admin-assets/` 保留反代前缀；不得手改产物或引入 CSP 内联样式/脚本。
- [影院片库与追更](docs/unified-cinema.md#影院片库与追更)按本地 STRM 映射与严格单类型 NFO 身份分页，发现页最近转存排除已被换源替代的旧记录。「在看作品」只展示已订阅且未完结的季；订阅与取消写库均持片库共享 `playback_lease()`（维护锁下返回 409 `cinema_busy`），支持未开播正季提前订阅并拒绝 `Season 00` 特典季，取消追更保留日历、文件和其他原因的置顶。前端以修订序号隔离静默片目刷新与订阅切换竞态，切季/切版本请求失败回滚原选择。智能点播首轮可请求 `prefer_saved`，仅远端确认成功时直接签发复用候选。变更后回归 `apps/server/tests/test_cinema_collections.py`、`apps/server/tests/test_search_recall_ticket_b.py` 和 `tests/e2e/verify_cinema_collections_ui.py`。

视觉契约是方案 A「客厅影院」与无框工作台：默认深海午夜蓝深色主题（`#101925` 画布、`#192639` 柔面、`#26364B` 轻面、`#FFE1A9` 暖金主动作），并提供配套浅色主题（`#F6F7FA` / `#FFFFFF` / `#8E5E19` 文字强调）。实心动作与选中态使用 `--accent-action` / `--accent-ink` 配对，浅色动作背景为 `#F0C97E`。主容器保留舒展留白、行高和发丝线分隔；管理 KPI 使用 30px tabular 数字，无外框或竖线。次按钮与输入用柔和底色，轻动作透明，危险动作淡红底。

壳层采用双模式：`#cinema` 为全宽影院，管理路由宽于 960px 时使用 190px 三组侧栏。顶栏 76px，730px 及以下 58px，另计安全区；实际 Hero 可见性决定顶栏渐变。桌面全部功能面板和移动抽屉共享焦点循环、背景 inert、关闭回焦，抽屉纵向滚动。控件默认至少 44px，仅宽于 730px 的精细指针模式可降至 36px。片库/发现使用整页海报网格（桌面五列、390px 三列、320px 两列）；搜索在最宽 560px 的原生弹窗中，结果按容器排两列、内容宽达到 440px 时三列，加载/错误/空结果就近显示。页面留白不得覆盖业务 `dialog`，吸顶筛选与页签保留不透明主题背景。海报仅允许规范 HTTPS TMDB 图片，沿用 `img-src 'self' data: https://image.tmdb.org`，首屏精选图 eager，片卡 lazy，均使用 async/no-referrer；无图或失败使用确定性文字封面。零外链字体/脚本，零内联样式/脚本。手机底栏当前项使用文字强调色，详情主操作在海报下方同行。当前验证范围见[影院界面验收](docs/web-ui-acceptance.md#2026-12-25-影院界面修复)。

详情保留单张海报 Hero、季集与并排四步真实点播状态，960px 及以下单列；视觉上只保留一个 `#cinemaSeason` 选季控件，版本选择同行。保留智能择源同步操作门禁、generation 隔离、独立 pollError；`preserved` 不标记重新核验完成。管理页统一使用候选分享的业务弹窗交互：主面保留摘要，详情、编辑和结果按需打开；720px 及以下为底部抽屉。字段保持挂载、关闭保留草稿、隐藏校验主动定位、检查结果可重开，危险确认与 dirty/CAS 不变。实现与验收见 `docs/management-interactions.md`。精细指针桌面控件至少 36px、触屏/窄屏至少 44px，320–1440px 零横向溢出。完整视觉与可访问性以 `DESIGN.md` 和浏览器实测为准。

[登录与跨页点播修复](docs/web-ui-acceptance.md#2026-12-25-登录与跨页点播)已在本机部署。普通登录直接进入目标页。影院浮条只操作当前播放器，管理页通过顶栏「点播任务」恢复原任务，重新查询播放入口，保留草稿离页确认。对应浏览器回归为 `tests/e2e/verify_task_shortcut_ui.py`。

## 业务与数据保护

[日更阶段续跑](docs/automation.md#同日续跑)仅复用同日未完成报告中的白名单成功阶段。本地淘汰与末尾清理均在独占维护锁及事务内实时重查非 STRM 真实媒体、`user_pinned`（含 NFKC 半全角标点、可选年份与历史 `(OVA)` 归一化）及活跃转存保护集，孤儿元数据清理须确认本轮 Jellyfin 扫描成功。[待上架批量与顺序](docs/automation.md#待上架批量与顺序)按到期积压在 20–60 项间动态扩容并受日更剩余时间限制，上架阶段在确认时间预算未耗尽后才推进 `next_check_at`。worker 启动补排沿用原任务队列、时间表、失主恢复核验，且在 `daily_update_status.json` 已记录同 `run_id` 完整完成时跳过重复入队。专项回归见 `apps/server/tests/test_daily_resume.py`。

`drives.py` 按分享调用 `driver_for_share`，已有任务按持久 `pan_type` 调用 `driver_for_row`。内建五盘与插件均组合为 `TransferService(drive)`。作品身份、选集、季锁和保存意图留在公共层。`Drive` 描述协议，`DrivePaths` 解释读写路径，原生操作走 `service.drive`。`QuarkDrive` 负责夸克协议与 OpenList 挂载操作。`LeasedOperations` 在服务和适配器公开方法调用时校验同一驱动代次，已取出的绑定方法也受控。跨调用持锁用 `operation(service)`。

空类型只兼容历史夸克任务。未知、未启用、能力不符或跨盘换源一律拒绝。阿里云盘、115、天翼、百度各限一个账号，默认关闭。合成测试不能证明真实授权、云写、删除、挂载或设备播放已通过。

`transfer_confirmation.py` 的 `SaveConfirmation` 统一首次保存、接续、同盘换源与隔离恢复。只有新选片且确认目标不存在时才可提交单文件。先绑定父目录、持久化意图，再核对原行和账号。未知结果只查原任务和目标。回读并核对文件，改名后重新枚举。SQLite 写事务比较原行，原子写入状态和清理队列。候选先存为 `found`，入口激活回读通过后才能事务发布并写入收据。

网盘驱动插件契约见 `docs/drive-plugins.md`：`drive_plugin_bundle.py` 只从管理员本机目录发现 `manifest.json` + `adapter.py`，扫描不执行，显式 load 使用摘要校验的可信 Python、api_version 1 和 MountedDrive。无 Web 上传、远程 pip、自动依赖安装或沙箱承诺。插件继续复用唯一 TransferService；搜索插件不能承担网盘协议。

`drive_plugins.py` 在共享 `DATA_DIR/drive-runtime/plugins.json`（schema 2、0600）保存 active/draining/unloaded、revision 与不可变 generation，通过同一控制锁和每盘 flock 实现停止新接单、等待在途、空闲卸载与 resume。内建五盘也受门禁，初始 active；四个新增账号 enabled 默认 false 是独立设置。busy 只表示在途网盘调用，不统计物理播放器。API/Worker 使用同一插件目录和共享运行状态，`VOD_DRIVE_PLUGIN_DIR[_FILE]` 默认回退 BASE_DIR/drive-plugins；GET发现不执行，PUT统一Bearer/CAS，旧实例不可接管新generation。

[播放生命周期](docs/architecture.md#播放生命周期)由 `quark_vod.main:create_app` 和 ASGI lifespan 装配。CLI 保持单 worker 和关闭访问日志。每轮追更单独持有 `Playback`。客户端、工作池、能力探测、预取、字幕恢复和媒体流资源不可放回模块全局。配置、Cookie、网盘设置与驱动变更在成功提交后使本实例旧结果失效。停止接单后等待已接收的保存任务和从属工作结束。运行 `test_playback_architecture.py` 和 `test_playback_lifecycle.py`，边界与复验见 [Round 3](docs/architecture-round-3.md)。

点播与预热只共享同一作品、季集、版本和播放配置代次尚未完成的任务；`POST /preheat` 校验 Cookie 会话同源 Origin（缺失或跨源返回 403 `csrf_rejected`），并区分显式 `Season 00` 特典集（`s=0, e>0`）与电影（`s=0, e=0`）。`application/playback/coordinator.py` 对等待结果和就绪缓存命中执行同一复核，在片库共享租约与驱动租约内确认当前发布记录、路径、owner、代次和媒体版本；网页试播（`web=1`）统一签发同源 `/media/{id}` 或 `/clean` 代理流并遵守 `media-src 'self'` CSP。`media_api.py` 对每次新 `/media` 请求和带 `transfer_id` 的 `/clean` 请求重新核验并持租约至首个上游响应打开，后者还须匹配播放挂载路径。独立 `/clean` 仍受来源白名单约束。卸载不能撤回已打开的主机流和外部直链。

原生公共 HTTP/路径实现位于 `drive_common.py`，内建盘只访问源码限定 HTTPS 主机，外部盘使用经审阅且与类声明一致的 manifest api_hosts；公共 HTTP 不随重定向、不自动重发云写，可信 Python 不具有沙箱隔离。保存前复核原父目录中的精确文件身份；未知提交只查原任务/目标。115 分享接收没有任务查询协议，不得虚构 ID 或在未知时重收。天翼完成状态缺少明确合法失败计数仍为 unknown。百度 `root_id` 是原生绝对目录路径，不能填数字 fs_id 或 OpenList 路径；保存仅允许经 `folder_id` 回映射确认的直接 `vod_…` 子槽位。OpenList 原生授权必须同账号、同根目录，启用的各盘读写根目录不得重叠；完整协议与限制见 `docs/multi-drive.md` 和 `docs/providers/`。

`drive_accounts.py` 管理 `DATA_DIR/drive-settings.json`（schema 1、0600、锁与原子 CAS），WebUI「其他网盘」和 `/api/admin/drives` 共用 revision；凭据只写、留空保留、清除需显式声明，冲突保留非秘密草稿。环境回退为 `VOD_DRIVE_<ID>_<FIELD>`，字符串字段支持 `_FILE`；已保存私密值覆盖环境。阿里原生 refresh token 仅在真实账号核验后对仍匹配旧值的私密配置 CAS 轮换，不覆盖更新凭据、不增加公开 revision；环境/外部 secret file 是只读来源，须运维更新，不能承诺重启后自动续期。

`drive_owners.py` 在 `DATA_DIR/drive-owners/<状态库绝对路径摘要>/<transfer-id>.json` 绑定网盘、稳定账号、根目录和读写映射。夸克另绑 OpenList 服务，外部驱动另绑实现摘要。新提交前将规范父路径和原生目录 ID 的摘要写入 `destination`，目标回读后在 `object` 保存目标 FID、大小和写路径摘要。旧 owner 按已有字段核验。历史夸克无 owner 可兼容读取，禁止自动认领或删除。缺少历史目标 FID 的已完成任务仅允许通过[显式预检和冻结摘要](docs/transfer-recovery.md#夸克历史归属核查)认领。其他盘已有远端状态或意图却缺少绑定时停止。恢复需保留原库路径、WAL 一致快照、完整 owner 与运行树、初始化标记、插件、私密配置和凭据来源。

`cleanup.py` 的 `_delete_registered` 统一配额、到期和错配清理。在维护锁和驱动租约内核对保护、活跃队列、共享引用、未决意图和对象身份。Jellyfin 集成必须能还原 STRM。还原为 pending 后再查入口、保护、引用和云端清单。原生删除锁定目标 ID 和大小，OpenList 路径删除关闭重登重放（`retry=False`）。只有后端确认成功，才在事务中复核原行、标记 `cleaned` 并结束活动队列。证据不足即保留，禁止清空回收站。

2026-12-23 匹配修复见[验证记录](docs/source-identity-validation.md)。实际目录用 `work_metadata.py` 在分类内按唯一目录定位。旧电影目录缺少年份时，用片目和 NFO 的年份核验作品，保留原路径。电影匹配在排序、精确选择和人工确认前拦截明确季集标记，技术标签由 `release_tokens.py` 分段解释。短期选片引用由 `selection_snapshot.py` 持有。新保存复查完整文件清单，已有保存只接续原任务，其他选择不得复用原结果。具体约定见[选片与保存](docs/source-identity.md#选片复查和保存)。

资源身份以 `source_identity.py` 为唯一判断内核，查包、审计、保存、换源与恢复共用可信作品上下文。多语别名组合、准确状态、冻结确认/撤销及跨进程记忆见 `docs/source-identity.md`；未知尾注不作为技术规格忽略，明确改编冲突不能被确认或 AI 推翻。人工记忆位于独立 0600 文件，按账号/分享/目录/作品/元数据及精确文件隔离，与主库迁移独立。实现、安装验收、dev CI 与本机部署分别记录在 `docs/source-identity-validation.md`。

综艺分类与期数映射见 `docs/unified-cinema.md`、`docs/share-profile.md`：TV Reality/Talk 新作品进入 `综艺`，已有作品通过精确 TMDB ID 复用原存储分类，不自动搬库。期数/上下段使用已核验 TMDB 分集名或精确本地 NFO，带日期文件必须一致，不能按上下期倍数猜集数；有限拆字/繁体转换仍须完整作品身份。回归为 `apps/server/tests/test_variety_episode_identity.py`。

管理 API（含多网盘配置与检测）接受 Authorization Bearer [SECRET] 登录后使用独立签名会话 Cookie。支持未设环境变量令牌时通过 `/api/setup/admin-token` 在 WebUI 完成一次性初始化（16–256 个可见 ASCII 字符，写为 `0600` 文件 `DATA_DIR/admin-token` 后永久锁定 409）。Cookie 覆盖由 `POST /api/admin/cookie` 单独管理。OpenList、夸克挂载、TMDB 与 Jellyfin 基础接入可通过 `/api/admin/runtime-settings` 写入 `0600` 文件 `DATA_DIR/runtime-settings.json` 并热生效，密钥保持只写不回显；`deploy/compose/compose.all-in-one.yml` 通过 `VOD_DEFAULT_PANSOU_URL` 为空配置首次启动自动写入默认 PanSou 节点。所有自动任务、AI、Jellyfin 和破坏性维护仍默认为显式 opt-in；`auto_sync` 已退役，人工单次运行不改变计划。模型 endpoint、主备模型、推理设置和任务设置是 revisioned 数据，凭据继续来自显式环境/文件，改变仅作用于下次任务快照。

工作台预检冻结服务端登记身份；浏览器不得提交任意路径、URL 或命令。作品/季集/参数变化立即作废旧预检；执行仍提交冻结 `preview_id`、revision、幂等 key，并由服务端再次核验。

保留精确文件身份、持久 save intent、library/work 锁、只读 WAL-aware 外部数据库、观看/收藏保护，以及 owner/mode/ACL/xattr 保持的原子元数据替换。保护未知、云写结果不明或枚举不完整时停止修改；不得盲目重试、清空回收站或以旧数据库覆盖后续活动。

未知提交不自动过期。管理员可经转存任务页的只读冻结核验，明确接受重复文件风险后，保留旧 intent 并在独立目录创建唯一恢复候选；重复操作接续同一候选，不能删除旧记录来解锁。原保护、维护与作品锁继续适用，旧对象不自动清理。协议与边界见 `docs/transfer-recovery.md`。

API 与独立 worker 使用同一安装版本、配置和共享数据目录。任务使用固定 ID、有界独立进程和原共享队列，最多两个执行槽；不新增调度器，不与旧 cron 重叠。Sources revision 是搜索快照 fingerprint，只保护节点配置 CAS，不改变媒体、队列、schema 或原有维护锁。

Spider 配置只引用源码审核的 production 规则名称/版本及精确 HTTPS origin；fixture_only 规则不能进入持久配置。生产节点默认关闭，启用须走正式管理 CAS，避免同域重复节点同时请求。搜索维持 7.5 秒绝对预算及最多五槽，按 provider 公平派发；有其它节点待完成时，高分早停需要两个独立配置节点的匹配来源证据。候选或 canary 成功不代表夸克文件身份和播放已通过。

分享画像使用独立 `share_profile_cache.db`（0600/WAL、有界 TTL/LRU），独立于主库 schema 4，不持久化凭据或分享文件 token。画像与目录浏览允许明确截断，严格转存/审计枚举仍 fail-closed。新增批量/原始文件检查只接受服务端候选 token；画像排序和原生尺寸不能绕过作品、年份、季集、版本及精确 fid 校验，所有画质提示仍 `verified=false`。实现与接口见 `docs/share-profile.md`。

同季分享/画质/目录轨道由 `season_preferences.py` 保存至私密 `season_preferences.json`，不增加主库迁移。混包精确文件选择决定轨道；有效人工偏好与跨源降级前的高清 auto 主源保持优先。历史审计/转存提供季锁兜底，完整证明缺集的锁源沉底。已播且严格匹配的其它集只补本地零空间占位，不整季转存；WebUI 提供三态选集、季锁条、`populate-season`、布尔 `apply_season` 与不打断 job/播放器的静默刷新。协议、边界与回归入口见 `docs/season-consistency.md`。

## 验证与交付

历史归属、自动追更授权、缺失入口修复、日历与整剧进度隔离、预热坐标、保护标记和作品 NFO 的联合离线回归入口为 `apps/server/tests/test_continuous_round2.py`。追更与清理使用不同授权范围，预热前须重读日历。详见[单季交付](docs/automation.md#追更轮换与逐条失败)和[影院片库](docs/unified-cinema.md#影院片库与追更)。

工作树的追更并发、分季补集、置顶年份、未播入口清理及缓存失效回归见 [apps/server/tests/test_continuous_round4.py](apps/server/tests/test_continuous_round4.py)。自动预热在每次转存前复核订阅，磁盘变更的刷新待办独立于订阅修订。相关约定见[追更轮换](docs/automation.md#追更轮换与逐条失败)、[待上架进度](docs/automation.md#待上架批量与顺序)、[播放分块](docs/architecture.md#播放模式)和[分享画像缓存](docs/share-profile.md#私密持久缓存)。

多网盘变更须覆盖共享状态机/owner、自愈、配置 CAS/只写、各原生协议与前端设置；入口为 `apps/server/tests/test_multi_drive_service.py`、`test_multidrive_selfheal.py`、`test_drive_settings.py`、`test_alipan_drive.py`、`test_p115_drive.py`、`test_cloud189_baidu_drives.py` 和 `apps/admin/test/drive-settings.test.tsx`，原夸克/恢复/换源/播放保护回归继续执行。测试只用合成凭据，不为离线测试引入真实账号授权。

驱动插件变更另覆盖 `apps/server/tests/test_drive_plugin_bundle.py`、接单状态跨进程专项和 `apps/admin/test/drive-plugins.test.tsx`；验证只读发现、受信任加载、摘要CAS、排空/卸载、旧generation及外部owner拒绝、统一Bearer，以及前端取消、busy、冲突保留和迟到响应。只写了用例不得标记通过。

修改后运行相关单元/业务回归；前端至少运行 `make web-typecheck web-test web-build web-check` 与 `npm run -w @quark-vod/admin lint-format`。浏览器与真实 API/worker 检查见 `CONTRIBUTING.md`。fixture 使用合成凭据、临时状态与合成媒体，不访问真实账号。

同季一致性回归集中于 `apps/server/tests/test_season_consistency_and_populate.py`、`apps/admin/test/cinema-flow.test.tsx` 与 `tests/e2e/verify_season_consistency_ui.py`；浏览器同时回归 `verify_share_profile_ui.py`、`verify_ui_phase2.py` 和 `verify_mobile_ui.py`。长列表筛选吸顶与 H5 布局契约及清单见 `docs/filter-mobile-layout.md`，验收结果与历史发行门禁分别记录在 `docs/web-ui-acceptance.md`。

包变更需新建非 editable wheel/sdist 安装验证，以及非 root/只读根/资源受限容器检查。只带项目 wrappers，不捆绑第三方 FFmpeg/jq。未通过的门禁不得记为完成；健康、页面可见、fixture 成功不代表实际云写或播放器验收。

临时工作使用独立任务目录；独有成果归正式仓库并核对后回收临时副本，保留现役依赖、配置和数据。清理遵守部署环境的保留规则。提交、推送、公开发行、生产切换或替换生产 cron 均按当次明确授权与部署文档执行。

运行锁身份保护使用独立的 drive-runtime schema 2（SQLite 主库为 schema 4）。普通复制恢复或旧 schema 1 状态须在全部 API/Worker/旧写者停止后，先用 `quark-vod drives rebind-locks` 只读预检，再以冻结摘要、`--apply --writers-stopped` 显式重绑锁并轮换全部运行代次；保留驱动状态、账号和 owner。不得删标记或在线重建锁。完整步骤见[驱动离线恢复](docs/drive-plugins.md#离线重建锁绑定)。
