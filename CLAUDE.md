# Quark-VOD 开发契约

本机运行 Quark-VOD 4.0.0，SQLite schema 4。4.0.0 已推送至 dev 分支，尚未打标签公开发布 Release。应用按业务职责分层，公开 HTTP 接口和转存保护保持明确契约。旧内部 Python 导入已移除。视觉沿用影院海报网格与无框管理列表，历史视觉验收见 `docs/web-ui-acceptance.md`。

## 4.0 开发入口

详见 [4.0 架构与验收](docs/refactor-4.0.md)。`app/main.py` 只装配应用，路由按媒体、配置、运维、转存和影院分组。业务库 DDL、升级及校验由 `state_schema.py` 持有，事务由 `db.py` 管理。影院业务使用 `integrations/hometheater/cinema/` 包。禁止不支持 schema 4 的版本连接现役库，回退到 3.7.0 须执行[恢复步骤](docs/unified-migration.md)。

## 综艺选期与追更

[综艺模式](docs/variety.md)按作品和季保留主键。搜索先核实季号，页面按期数和上下段组织内容，附加内容按订阅范围处理；网盘发现不会创建集号或触发转存。R6 支持可信片源提前补期：仅在看最新季、同季人工锁定且完整画像通过连续期数和日期节奏核验时，创建带 `qvprovisional` 的本地 pending STRM/NFO 与来源审计，零转存、零云写；正式分集出现后逐期复核身份、季集、版本和精确文件。TMDB 正式分集补录只回填缺失元数据，保留原 STRM、转存、远端路径和观看记录，冲突时停止。详见 [综艺选期与追更](docs/variety.md)。

## 4.0 本机部署与验收

2026-12-22 匹配率彻底修复 Phase 2（反审核插针/装饰标签与中性子目录、可信 `share_title` 身份继承、剧集 S01 ±1 年容忍与电影严格年份隔离、候选预算防饥饿、实时 `/play` 与 WebUI 按需深搜、4 源粘性多包分季补齐、受控 AI 身份裁决器 `source_identity_ai.py`，配合本机 931 篇 NFO TMDB `<aka>` 别名回填与 PanSou 12 插件切换）已部署为 `4.0.0-match-phase2-20261222`。对应源码提交 `07e0362bd2bf6649311c69856b3452662e5cbb07` 已推送至 `dev`；实现与验收见 `docs/source-identity.md`、`docs/search-recall.md`、`docs/season-consistency.md`、`docs/automation.md`。

现役镜像为 `quark-vod:4.0.0-match-phase2-20261222`（ID `sha256:2b45145a3c7910dc3cb1cf3a61149a80a69eb2f92b591032423630a3ed44d073`），发行目录 `/home/dong/releases/quark-vod/4.0.0-match-phase2-20261222`，唯一 worker PID `1339168`。Python 离线回归 111 个 unittest 文件 / 1,733 项及 `test_name_parser.py` 39 项全部通过；Node 22 断网前端门禁 13 个文件 / 218 项通过，TypeScript、格式、10 个内容寻址资源的构建与检查均通过。源码、wheel、sdist、worker venv 与容器的 155 个应用文件逐文件 SHA-256 一致（`dc4fbd708431a510ae42cebebe500c6fa3da97c519f90e644cfdf2f5cec8d243`）；wheel、sdist 与非 root / 只读根 / 无外网容器均通过 19 项安装校验与 `pip check`。详见[2026-12-22 本机部署记录](/home/dong/projects/hometheater/docs/quark-vod-4-deployment.md#匹配率-phase-2-本机部署与验收)。未执行真实云端写入、实体设备播放或自然计划专项验收，未打公开 Release 标签。

应用回滚目标为 `4.0.0-deep-review-r2-20261222`（镜像 `sha256:a36c95face4365cc2a81234cf9e02cfe8d5cc59a7e37bd3fab7db4189bc5ef56`，目录与镜像均完整保留），步骤以[现役发行回滚说明](/home/dong/releases/quark-vod/4.0.0-match-phase2-20261222/ROLLBACK.md)为准。停写快照 `/home/dong/backups/quark-vod/4.0.0-match-phase2-20261222-state-before-switch` 含 32,088 个常规文件、主库及附属 SQLite 库、私有运行配置、owner 与 drive-runtime。主库 schema 4、完整性检查通过且无外键错误。新版本与切换前 `4.0.0-deep-review-r2-20261222` 分别在独立副本完成 `drives rebind-locks` 离线重绑演练；14 张业务表逻辑摘要和 5 项序列与停写快照及线上主库逐项一致。

切换保留 23,829 条 `strm_map`、108 条 `transfers` 与 168 条 `plays`；`data/search.json` 未改变（`d71aa5b477f6136479912de9e59186d2ab8d47ad89cb1b051a7d2bc4887ebbe7`）。线上只读验收覆盖容器健康与限额、`8099/admin` 与 `8091/services/vod/admin` 双入口、20 个逐字节一致的静态资源及安全头、管理 API 401/200 鉴权与唯一 worker 心跳。

## 职责与事实来源

历史验证见[分页修复](docs/quark-inventory-metadata-fix.md)、[深度审计](docs/audit-recheck-20261212.md)、
[剩余问题修复](docs/remaining-audit-fixes-20261212.md)、[第二轮审计](docs/post-fix-audit-20261212.md)和[回归](docs/post-fix-audit-fixes-20261212.md)。
2026-12-22 本机发行的解析器版本为 3。当前源码的解析器版本为 4，升级后版本 3 及更早的人工确认须重新预览确认。真实云写、设备播放和自然调度须分别验收。

包统一拥有点播协调、影院管理、可选 hometheater jobs、工作台与源码版 Jellyfin wrappers。每项能力只保留一个实现，不导入相邻 hometheater checkout，不恢复旧 `app/jobs` 镜像。旧宿主目录是部署，不是源码依赖。

修改相应契约前读取 `README.md`、`docs/architecture.md`、`docs/unified-cinema.md`、`docs/automation.md`、`docs/unified-migration.md`；前端另读 `web/README.md`、`PRODUCT.md` 与 `DESIGN.md`。源码与真实测试优先于历史验收描述。

## 前端

- `web/src/` 是唯一前端源码，所有业务页为声明式 Preact/TypeScript，strict 类型检查；使用现有 core/state/组件，不以旧 DOM 初始化器或 HTML 字符串包装迁移。
- Vite 8、Preact、Signals、TypeScript 与测试依赖仅用于构建/开发。API 直接提供已打包同源静态资源，不增加生产 Node 服务或 CDN。
- 唯一 HTTP 入口为 `core/http.ts`；页面使用 `usePageScope`，同 key 请求序列和卸载 AbortController 隔离迟到响应。会话 epoch 改变后旧响应及旧 401 不能影响新会话。
- 管理令牌只在 JS 内存；不得进入浏览器存储、Cookie、URL、DOM 属性或日志。提交连接立即清空输入。通知 token 保持只写，Cookie 提交立即清空，不能从服务端响应回填秘密。
- 3 组 11 个管理路由，加 `#cinema` 点播主视图；兼容别名与 `#tasks/<run-id>` 深链保留。dirty 表单通过统一路由守卫；读取 revision、保存与冲突保留输入是同一状态机，不能静默重读覆盖。
- 保留既有稳定控件 ID。表格、局部提示、确认框、报告、描述列表和标尺使用共享组件；危险确认写明对象、ID/范围、风险与具体动词。
- 只能由 `web/scripts/build.mjs` 生成 `static/admin*`。最终文件字节 SHA-256 前 12 位参与文件名，当前 10 个资源，构建限定 8–12；后端/Hub 32 资源白名单不放宽。相对 `admin-assets/` 保留反代前缀；不得手改产物或引入 CSP 内联样式/脚本。

视觉契约是方案 A「客厅影院」与无框工作台：默认深海午夜蓝深色主题（`#101925` 画布、`#192639` 柔面、`#26364B` 轻面、`#FFE1A9` 暖金主动作），并提供配套浅色主题（`#F6F7FA` / `#FFFFFF` / `#8E5E19` 文字强调）。实心动作与选中态使用 `--accent-action` / `--accent-ink` 配对，浅色动作背景为 `#F0C97E`。主容器保留舒展留白、行高和发丝线分隔；管理 KPI 使用 30px tabular 数字，无外框或竖线。次按钮与输入用柔和底色，轻动作透明，危险动作淡红底。

壳层采用双模式：`#cinema` 为全宽影院，管理路由宽于 960px 时使用 190px 三组侧栏。顶栏 76px，730px 及以下 58px，另计安全区；实际 Hero 可见性决定顶栏渐变。桌面全部功能面板和移动抽屉共享焦点循环、背景 inert、关闭回焦，抽屉纵向滚动。控件默认至少 44px，仅宽于 730px 的精细指针模式可降至 36px。片库/发现使用整页海报网格（桌面五列、390px 三列、320px 两列）；搜索在最宽 560px 的原生弹窗中，结果按容器排两列、内容宽达到 440px 时三列，加载/错误/空结果就近显示。页面留白不得覆盖业务 `dialog`，吸顶筛选与页签保留不透明主题背景。海报仅允许规范 HTTPS TMDB 图片，沿用 `img-src 'self' data: https://image.tmdb.org`，全部 lazy/async/no-referrer；无图或失败使用确定性文字封面。零外链字体/脚本，零内联样式/脚本。当前实现及验收边界见 [UI 样式修复](docs/ui-style-fixes-20261223.md)。

详情保留单张海报 Hero、季集与并排四步真实点播状态，960px 及以下单列；视觉上只保留一个 `#cinemaSeason` 选季控件，版本选择同行。保留智能择源同步操作门禁、generation 隔离、独立 pollError；`preserved` 不标记重新核验完成。管理页统一使用候选分享的业务弹窗交互：主面保留摘要，详情、编辑和结果按需打开；720px 及以下为底部抽屉。字段保持挂载、关闭保留草稿、隐藏校验主动定位、检查结果可重开，危险确认与 dirty/CAS 不变。实现与验收见 `docs/management-interactions.md`。精细指针桌面控件至少 36px、触屏/窄屏至少 44px，320–1440px 零横向溢出。完整视觉与可访问性以 `DESIGN.md` 和浏览器实测为准。

## 业务与数据保护

`drives.py` 按分享调用 `driver_for_share`，已有任务按持久 `pan_type` 调用 `driver_for_row`。内建五盘与插件均组合为 `TransferService(drive)`。作品身份、选集、季锁和保存意图留在公共层。`Drive` 描述协议，`DrivePaths` 解释读写路径，原生操作走 `service.drive`。`QuarkDrive` 负责夸克协议与 OpenList 挂载操作。`LeasedOperations` 在服务和适配器公开方法调用时校验同一驱动代次，已取出的绑定方法也受控。跨调用持锁用 `operation(service)`。

空类型只兼容历史夸克任务。未知、未启用、能力不符或跨盘换源一律拒绝。阿里云盘、115、天翼、百度各限一个账号，默认关闭。合成测试不能证明真实授权、云写、删除、挂载或设备播放已通过。

`transfer_confirmation.py` 的 `SaveConfirmation` 统一首次保存、接续、同盘换源与隔离恢复。只有新选片且确认目标不存在时才可提交单文件。先绑定父目录、持久化意图，再核对原行和账号。未知结果只查原任务和目标。回读并核对文件，改名后重新枚举。SQLite 写事务比较原行，原子写入状态和清理队列。候选先存为 `found`，入口激活回读通过后才能事务发布并写入收据。

网盘驱动插件契约见 `docs/drive-plugins.md`：`drive_plugin_bundle.py` 只从管理员本机目录发现 `manifest.json` + `adapter.py`，扫描不执行，显式 load 使用摘要校验的可信 Python、api_version 1 和 MountedDrive。无 Web 上传、远程 pip、自动依赖安装或沙箱承诺。插件继续复用唯一 TransferService；搜索插件不能承担网盘协议。

`drive_plugins.py` 在共享 `DATA_DIR/drive-runtime/plugins.json`（schema 2、0600）保存 active/draining/unloaded、revision 与不可变 generation，通过同一控制锁和每盘 flock 实现停止新接单、等待在途、空闲卸载与 resume。内建五盘也受门禁，初始 active；四个新增账号 enabled 默认 false 是独立设置。busy 只表示在途网盘调用，不统计物理播放器。API/Worker 使用同一插件目录和共享运行状态，`VOD_DRIVE_PLUGIN_DIR[_FILE]` 默认回退 BASE_DIR/drive-plugins；GET发现不执行，PUT统一Bearer/CAS，旧实例不可接管新generation。

点播与预热只共享同一作品、季集、版本尚未完成的任务。`server.py` 对等待结果和就绪缓存命中执行同一复核，在片库共享租约与驱动租约内确认当前发布记录、路径、owner、代次和媒体版本。`media_api.py` 对每次新 `/media` 请求和带 `transfer_id` 的 `/clean` 请求重新核验并持租约至首个上游响应打开，后者还须匹配播放挂载路径。独立 `/clean` 仍受来源白名单约束。卸载不能撤回已打开的主机流和外部直链。

原生公共 HTTP/路径实现位于 `drive_common.py`，内建盘只访问源码限定 HTTPS 主机，外部盘使用经审阅且与类声明一致的 manifest api_hosts；公共 HTTP 不随重定向、不自动重发云写，可信 Python 不具有沙箱隔离。保存前复核原父目录中的精确文件身份；未知提交只查原任务/目标。115 分享接收没有任务查询协议，不得虚构 ID 或在未知时重收。天翼完成状态缺少明确合法失败计数仍为 unknown。百度 `root_id` 是原生绝对目录路径，不能填数字 fs_id 或 OpenList 路径；保存仅允许经 `folder_id` 回映射确认的直接 `vod_…` 子槽位。OpenList 原生授权必须同账号、同根目录，启用的各盘读写根目录不得重叠；完整协议与限制见 `docs/multi-drive.md` 和 `docs/providers/`。

`drive_settings.py` 管理 `DATA_DIR/drive-settings.json`（schema 1、0600、锁与原子 CAS），WebUI「其他网盘」和 `/api/admin/drives` 共用 revision；凭据只写、留空保留、清除需显式声明，冲突保留非秘密草稿。环境回退为 `VOD_DRIVE_<ID>_<FIELD>`，字符串字段支持 `_FILE`；已保存私密值覆盖环境。阿里原生 refresh token 仅在真实账号核验后对仍匹配旧值的私密配置 CAS 轮换，不覆盖更新凭据、不增加公开 revision；环境/外部 secret file 是只读来源，须运维更新，不能承诺重启后自动续期。

`drive_owners.py` 在 `DATA_DIR/drive-owners/<状态库绝对路径摘要>/<transfer-id>.json` 绑定网盘、稳定账号、根目录和读写映射。夸克另绑 OpenList 服务，外部驱动另绑实现摘要。新提交前将规范父路径和原生目录 ID 的摘要写入 `destination`，目标回读后在 `object` 保存目标 FID、大小和写路径摘要。旧 owner 按已有字段核验。历史夸克无 owner 可兼容读取，禁止据此认领或删除。其他盘已有远端状态或意图却缺少绑定时停止。恢复需保留原库路径、WAL 一致快照、完整 owner 与运行树、初始化标记、插件、私密配置和凭据来源。

`cleanup.py` 的 `_delete_registered` 统一配额、到期和错配清理。在维护锁和驱动租约内核对保护、活跃队列、共享引用、未决意图和对象身份。Jellyfin 集成必须能还原 STRM。还原为 pending 后再查入口、保护、引用和云端清单。原生删除锁定目标 ID 和大小，OpenList 路径删除关闭重登重放（`retry=False`）。只有后端确认成功，才在事务中复核原行、标记 `cleaned` 并结束活动队列。证据不足即保留，禁止清空回收站。

2026-12-23 匹配修复见[验证记录](docs/source-identity-validation.md)。实际目录用 `work_metadata.py` 在分类内按唯一目录定位，标准化名称只用于比较。全包判定先于精确文件选择，电影平台和音轨由 `release_tokens.py` 分段解释。服务端短期选片引用由 `selection_snapshot.py` 持有，新增转存复查当前文件，已有未决保存先接续原目标。旧确认须重新预览。未部署时仍以本机部署记录为准。

资源身份以 `source_identity.py` 为唯一判断内核，查包、审计、保存、换源与恢复共用可信作品上下文。多语别名组合、准确状态、冻结确认/撤销及跨进程记忆见 `docs/source-identity.md`；未知尾注不作为技术规格忽略，明确改编冲突不能被确认或 AI 推翻。人工记忆位于独立 0600 文件，按账号/分享/目录/作品/元数据及精确文件隔离，与主库迁移独立。实现、安装验收、dev CI 与本机部署分别记录在 `docs/source-identity-validation.md`。

综艺分类与期数映射见 `docs/unified-cinema.md`、`docs/share-profile.md`：TV Reality/Talk 新作品进入 `综艺`，已有作品通过精确 TMDB ID 复用原存储分类，不自动搬库。期数/上下段使用已核验 TMDB 分集名或精确本地 NFO，带日期文件必须一致，不能按上下期倍数猜集数；有限拆字/繁体转换仍须完整作品身份。回归为 `tests/test_variety_episode_identity.py`。

管理 API（含多网盘配置与检测）统一 Bearer 鉴权。支持未设环境变量令牌时通过 `/api/setup/admin-token` 在 WebUI 完成一次性初始化（16–256 个可见 ASCII 字符，写为 `0600` 文件 `DATA_DIR/admin-token` 后永久锁定 409）。OpenList、夸克挂载、Cookie、TMDB 与 Jellyfin 基础接入可通过 `/api/admin/runtime-settings` 写入 `0600` 文件 `DATA_DIR/runtime-settings.json` 并热生效，密钥保持只写不回显；`compose.all-in-one.yml` 通过 `VOD_DEFAULT_PANSOU_URL` 为空配置首次启动自动写入默认 PanSou 节点。所有自动任务、AI、Jellyfin 和破坏性维护仍默认为显式 opt-in；`auto_sync` 已退役，人工单次运行不改变计划。模型 endpoint、主备模型、推理设置和任务设置是 revisioned 数据，凭据继续来自显式环境/文件，改变仅作用于下次任务快照。

工作台预检冻结服务端登记身份；浏览器不得提交任意路径、URL 或命令。作品/季集/参数变化立即作废旧预检；执行仍提交冻结 `preview_id`、revision、幂等 key，并由服务端再次核验。

保留精确文件身份、持久 save intent、library/work 锁、只读 WAL-aware 外部数据库、观看/收藏保护，以及 owner/mode/ACL/xattr 保持的原子元数据替换。保护未知、云写结果不明或枚举不完整时停止修改；不得盲目重试、清空回收站或以旧数据库覆盖后续活动。

未知提交不自动过期。管理员可经转存任务页的只读冻结核验，明确接受重复文件风险后，保留旧 intent 并在独立目录创建唯一恢复候选；重复操作接续同一候选，不能删除旧记录来解锁。原保护、维护与作品锁继续适用，旧对象不自动清理。协议与边界见 `docs/transfer-recovery.md`。

API 与独立 worker 使用同一安装版本、配置和共享数据目录。任务使用固定 ID、有界独立进程和原共享队列，最多两个执行槽；不新增调度器，不与旧 cron 重叠。Sources revision 是搜索快照 fingerprint，只保护节点配置 CAS，不改变媒体、队列、schema 或原有维护锁。

Spider 配置只引用源码审核的 production 规则名称/版本及精确 HTTPS origin；fixture_only 规则不能进入持久配置。生产节点默认关闭，启用须走正式管理 CAS，避免同域重复节点同时请求。搜索维持 7.5 秒绝对预算及最多五槽，按 provider 公平派发；有其它节点待完成时，高分早停需要两个独立配置节点的匹配来源证据。候选或 canary 成功不代表夸克文件身份和播放已通过。

分享画像使用独立 `share_profile_cache.db`（0600/WAL、有界 TTL/LRU），独立于主库 schema 4，不持久化凭据或分享文件 token。画像与目录浏览允许明确截断，严格转存/审计枚举仍 fail-closed。新增批量/原始文件检查只接受服务端候选 token；画像排序和原生尺寸不能绕过作品、年份、季集、版本及精确 fid 校验，所有画质提示仍 `verified=false`。实现与接口见 `docs/share-profile.md`。

同季分享/画质/目录轨道由 `season_preferences.py` 保存至私密 `season_preferences.json`，不增加主库迁移。混包精确文件选择决定轨道；有效人工偏好与跨源降级前的高清 auto 主源保持优先。历史审计/转存提供季锁兜底，完整证明缺集的锁源沉底。已播且严格匹配的其它集只补本地零空间占位，不整季转存；WebUI 提供三态选集、季锁条、`populate-season`、布尔 `apply_season` 与不打断 job/播放器的静默刷新。协议、边界与回归入口见 `docs/season-consistency.md`。

## 验证与交付

多网盘变更须覆盖共享状态机/owner、自愈、配置 CAS/只写、各原生协议与前端设置；入口为 `tests/test_multi_drive_service.py`、`test_multidrive_selfheal.py`、`test_drive_settings.py`、`test_alipan_drive.py`、`test_p115_drive.py`、`test_cloud189_baidu_drives.py` 和 `web/test/drive-settings.test.tsx`，原夸克/恢复/换源/播放保护回归继续执行。测试只用合成凭据，不为离线测试引入真实账号授权。

驱动插件变更另覆盖 `tests/test_drive_plugin_bundle.py`、接单状态跨进程专项和 `web/test/drive-plugins.test.tsx`；验证只读发现、受信任加载、摘要CAS、排空/卸载、旧generation及外部owner拒绝、统一Bearer，以及前端取消、busy、冲突保留和迟到响应。只写了用例不得标记通过。

修改后运行相关单元/业务回归；前端至少运行 `make web-typecheck web-test web-build web-check` 与 `cd web && npm run lint-format`。浏览器与真实 API/worker 检查见 `CONTRIBUTING.md`。fixture 使用合成凭据、临时状态与合成媒体，不访问真实账号。

同季一致性回归集中于 `tests/test_season_consistency_and_populate.py`、`web/test/cinema-flow.test.tsx` 与 `tests/verify_season_consistency_ui.py`；浏览器同时回归 `verify_share_profile_ui.py`、`verify_ui_phase2.py` 和 `verify_mobile_ui.py`。长列表筛选吸顶与 H5 布局契约及清单见 `docs/filter-mobile-layout.md`，验收结果与历史发行门禁分别记录在 `docs/web-ui-acceptance.md`。

包变更需新建非 editable wheel/sdist 安装验证，以及非 root/只读根/资源受限容器检查。只带项目 wrappers，不捆绑第三方 FFmpeg/jq。未通过的门禁不得记为完成；健康、页面可见、fixture 成功不代表实际云写或播放器验收。

临时工作使用独立任务目录；独有成果归正式仓库并核对后回收临时副本，保留现役依赖、配置和数据。清理遵守部署环境的保留规则。提交、推送、公开发行、生产切换或替换生产 cron 均按当次明确授权与部署文档执行。

运行锁身份保护使用独立的 drive-runtime schema 2（SQLite 主库为 schema 4）。普通复制恢复或旧 schema 1 状态须在全部 API/Worker/旧写者停止后，先用 `quark-vod drives rebind-locks` 只读预检，再以冻结摘要、`--apply --writers-stopped` 显式重绑锁并轮换全部运行代次；保留驱动状态、账号和 owner。不得删标记或在线重建锁。完整步骤见[驱动离线恢复](docs/drive-plugins.md#离线重建锁绑定)。
