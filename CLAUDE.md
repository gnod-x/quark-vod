# Quark-VOD 开发契约

本仓库为 Quark-VOD 3.7.0，SQLite schema 保持 3。正式视觉为现代影音站影院海报网格，其他管理页采用极简无框分隔列表，替代过度紧凑、硬边框与重复桌面导航。历史视觉验收见 `docs/web-ui-acceptance.md`，不得将历史门禁当作本轮多网盘验证结果。继承审核 DSL、来源多样性早停、公平五槽、OAuth 自动续期、转存恢复保护与 MP4 有界 Range；不改变 API/worker、队列、鉴权和保护协议。可移植默认值与合成 fixture 不得混入宿主配置。

## 职责与事实来源

本机现役为 `3.7.0-quark-inventory-20261212`。API 与唯一 worker 使用同一固定 wheel；
基于已推送的 `4b452a9098152489f370c83c842d40185436e0af` 加本地分页兼容修复，未自动提交或推送。
原提交的[五项 CI](https://github.com/gnod-x/quark-vod/actions/runs/48963081838) 为历史基线；本地修复另通过源码、安装包与固定镜像验收。
修复 N01 总数读取位置错误，线上《午夜规则》第 8 集本季锁源已检查通过，目录有完整 8 集。
回滚目标为 `3.7.0-post-fix-audit-20261212`，标准只读预检通过，实际回滚未执行；目标会重新引入已修复的分页故障。详见宿主部署记录。
部署及边界见[宿主记录](/home/dong/projects/hometheater/docs/quark-inventory-deployment.md)与[排查回归](docs/quark-inventory-metadata-fix.md)。
固定包与公开 3.7.0 release 分开维护，未创建新公开 release/tag。

深度审计 F01–F11 及 OAuth 会话/续期隔离已部署；[再复核](docs/audit-recheck-20261212.md)
记录旧包反例、模型目录别名兼容和验证边界。SQLite 仍为 3，解析器为 2，
旧解析器版本的人工确认须重新预览确认；真实云写、设备播放和自然周期须另有收据。

R01–R10 的实现、发行包验收和生产切换证据见[修复记录](docs/remaining-audit-fixes-20261212.md)。
Python 全量回归有一项前端构建检查因本机未安装 Node/Vite 而跳过；生产浏览器、云写、设备播放和自然周期仍须按各自边界另行验收。

现役部署后的[第二轮缺陷分析](docs/post-fix-audit-20261212.md)确认 N01–N10，
现已修复、推送并部署；实现、回归、生产验收与已知边界见[修复记录](docs/post-fix-audit-fixes-20261212.md)。

包统一拥有点播协调、影院管理、可选 hometheater jobs、工作台与源码版 Jellyfin wrappers。每项能力只保留一个实现，不导入相邻 hometheater checkout，不恢复旧 `app/jobs` 镜像。旧宿主目录是部署，不是源码依赖。

修改相应契约前读取 `README.md`、`docs/architecture.md`、`docs/unified-cinema.md`、`docs/automation.md`、`docs/unified-migration.md`；前端另读 `web/README.md`、`PRODUCT.md` 与 `DESIGN.md`。源码与真实测试优先于历史验收描述。

## 前端

- `web/src/` 是唯一前端源码，所有业务页为声明式 Preact/TypeScript，strict 类型检查；使用现有 core/state/组件，不以旧 DOM 初始化器或 HTML 字符串包装迁移。
- Vite 8、Preact、Signals、TypeScript 与测试依赖仅用于构建/开发。API 直接提供已打包同源静态资源，不增加生产 Node 服务或 CDN。
- 唯一 HTTP 入口为 `core/http.ts`；页面使用 `usePageScope`，同 key 请求序列和卸载 AbortController 隔离迟到响应。会话 epoch 改变后旧响应及旧 401 不能影响新会话。
- 管理令牌只在 JS 内存；不得进入浏览器存储、Cookie、URL、DOM 属性或日志。提交连接立即清空输入。通知 token 保持只写，Cookie 提交立即清空，不能从服务端响应回填秘密。
- 5 组、11 路由、兼容别名与 `#tasks/<run-id>` 深链保留。dirty 表单通过统一路由守卫；读取 revision、保存与冲突保留输入是同一状态机，不能静默重读覆盖。
- 保留既有稳定控件 ID。表格、局部提示、确认框、报告、描述列表和标尺使用共享组件；危险确认写明对象、ID/范围、风险与具体动词。
- 只能由 `web/scripts/build.mjs` 生成 `static/admin*`。最终文件字节 SHA-256 前 12 位参与文件名，当前 10 个资源，构建限定 8–12；后端/Hub 32 资源白名单不放宽。相对 `admin-assets/` 保留反代前缀；不得手改产物或引入 CSP 内联样式/脚本。

视觉契约是现代影音站与无框工作台：白色主区、极浅灰侧栏、深海青主动作；深色使用影院炭墨黑与薄荷青。主容器桌面 20–24px 留白、舒展行高，管理记录采用发丝线分隔，不用硬边框拼格、嵌套卡片或压扁 padding 省高度。KPI 是小标签与 24px tabular 大数字的无框指标组，无竖线。次按钮与输入用柔和底色，轻动作透明，危险动作淡红底。

宽于 960px 仅显示固定 236px 侧栏的全部 11 页入口，正文 `.subtabs` 隐藏；960px 及以下使用遮罩抽屉与同组轻页签。影院片库、发现与作品搜索正式使用 2:3 海报网格，桌面 5–6 列、390px 手机三列、320px 两列；网盘候选与包内文件保留清晰分隔列表。海报仅允许规范 HTTPS TMDB 图片，沿用 `img-src 'self' data: https://image.tmdb.org`，全部 `loading="lazy" decoding="async" referrerPolicy="no-referrer"`；无图或加载失败使用六组确定性低饱和深色文字封面。零外链字体/脚本，零内联样式/脚本。

详情保留单张海报 Hero、季集与并排四步真实点播状态，960px 及以下单列；视觉上只保留一个 `#cinemaSeason` 选季控件，版本选择同行。保留智能择源同步操作门禁、generation 隔离、独立 pollError；`preserved` 不标记重新核验完成。管理页统一使用候选分享的业务弹窗交互：主面保留摘要，详情、编辑和结果按需打开；720px 及以下为底部抽屉。字段保持挂载、关闭保留草稿、隐藏校验主动定位、检查结果可重开，危险确认与 dirty/CAS 不变。实现与验收见 `docs/management-interactions.md`。精细指针桌面控件至少 36px、触屏/窄屏至少 44px，320–1440px 零横向溢出。完整视觉与可访问性以 `DESIGN.md` 和浏览器实测为准。

## 业务与数据保护

网盘业务只保留 `TransferService` 一份；作品身份、选集、季锁、持久 intent、恢复、换源 journal/receipt 不得复制到适配器。`Drive`/`DrivePaths` 描述底层操作，`QuarkTransfer` 为组合夸克驱动的兼容入口。当前源码包含夸克及阿里云盘、115、天翼、百度四个新增原生协议适配器；四者默认 disabled，每盘仅一个账号，配置齐全且显式启用后才能执行。新任务按分享，恢复/播放/清理/自愈/强制重置按持久 `pan_type`；空类型仅兼容夸克，未知类型/关闭能力拒绝，跨盘换源仍拒绝。合成 fixture 通过不代表真实账号云写、删除、OpenList 映射或设备播放验收。

网盘驱动插件契约见 `docs/drive-plugins.md`：`drive_plugin_bundle.py` 只从管理员本机目录发现 `manifest.json` + `adapter.py`，扫描不执行，显式 load 使用摘要校验的可信 Python、api_version 1 和 MountedDrive。无 Web 上传、远程 pip、自动依赖安装或沙箱承诺。插件继续复用唯一 TransferService；搜索插件不能承担网盘协议。

`drive_plugins.py` 在共享 `DATA_DIR/drive-runtime/plugins.json`（schema 2、0600）保存 active/draining/unloaded、revision 与不可变 generation，通过同一控制锁和每盘 flock 实现停止新接单、等待在途、空闲卸载与 resume。内建五盘也受门禁，初始 active；四个新增账号 enabled 默认 false 是独立设置。busy 只表示在途网盘调用，不统计物理播放器。API/Worker 使用同一插件目录和共享运行状态，`VOD_DRIVE_PLUGIN_DIR[_FILE]` 默认回退 BASE_DIR/drive-plugins；GET发现不执行，PUT统一Bearer/CAS，旧实例不可接管新generation。

播放门禁不能描述成全盘媒体授权撤销：/media每次新HEAD/Range重核验当前代次与owner；服务端VOD clean链接带transfer_id+v时按版本/owner/代次gate。legacy/独立cleanURL继续原host白名单，已打开纯host字节流允许继续，外部OpenList直链不能撤回，不承诺卸载杀当前视频。

原生公共 HTTP/路径实现位于 `drive_common.py`，内建盘只访问源码限定 HTTPS 主机，外部盘使用经审阅且与类声明一致的 manifest api_hosts；公共 HTTP 不随重定向、不自动重发云写，可信 Python 不具有沙箱隔离。保存前复核原父目录中的精确文件身份；未知提交只查原任务/目标。115 分享接收没有任务查询协议，不得虚构 ID 或在未知时重收。天翼完成状态缺少明确合法失败计数仍为 unknown。百度 `root_id` 是原生绝对目录路径，不能填数字 fs_id 或 OpenList 路径；保存仅允许经 `folder_id` 回映射确认的直接 `vod_…` 子槽位。OpenList 原生授权必须同账号、同根目录，启用的各盘读写根目录不得重叠；完整协议与限制见 `docs/multi-drive.md` 和 `docs/providers/`。

`drive_settings.py` 管理 `DATA_DIR/drive-settings.json`（schema 1、0600、锁与原子 CAS），WebUI「其他网盘」和 `/api/admin/drives` 共用 revision；凭据只写、留空保留、清除需显式声明，冲突保留非秘密草稿。环境回退为 `VOD_DRIVE_<ID>_<FIELD>`，字符串字段支持 `_FILE`；已保存私密值覆盖环境。阿里原生 refresh token 仅在真实账号核验后对仍匹配旧值的私密配置 CAS 轮换，不覆盖更新凭据、不增加公开 revision；环境/外部 secret file 是只读来源，须运维更新，不能承诺重启后自动续期。

新原生任务由 `drive_owners.py` 在 `DATA_DIR/drive-owners/<STATE_DB绝对路径摘要>/<transfer-id>.json` 持久绑定网盘、稳定账号摘要、原生根目录与读写路径。读取、恢复与清理都核对 owner；已有远端对象/未决 intent 缺绑定时停止，不能按当前账号补认领或删 sidecar 解锁。备份/恢复必须同时保留 WAL-aware 主库快照、完整 owner 树、drive-runtime、drive-settings、原插件安装包、凭据来源及原有私密数据，并保持状态库路径关系；外部任务 owner 另绑定实现摘要，新摘要不能自动接管旧任务，同原摘要加载才继续核对原账号/路径，不删除绑定或运行状态解锁。本轮不迁移 SQLite schema 3。

资源身份以 `source_identity.py` 为唯一判断内核；查包、审计、保存、换源与恢复共用可信作品上下文。多语别名组合、准确状态、冻结确认/撤销及跨进程记忆见 `docs/source-identity.md`；未知尾注不作为技术规格忽略，明确改编冲突不能被确认或 AI 推翻。人工记忆位于独立 0600 文件，按账号/分享/目录/作品/元数据及精确文件隔离，不迁移 schema 3。实现、安装验收、dev CI 与本机部署分别记录在 `docs/source-identity-validation.md`。

综艺分类与期数映射见 `docs/unified-cinema.md`、`docs/share-profile.md`：TV Reality/Talk 新作品进入 `综艺`，已有作品通过精确 TMDB ID 复用原存储分类，不自动搬库。期数/上下段使用已核验 TMDB 分集名或精确本地 NFO，带日期文件必须一致，不能按上下期倍数猜集数；有限拆字/繁体转换仍须完整作品身份。回归为 `tests/test_variety_episode_identity.py`。

管理 API（含多网盘配置与检测）统一 Bearer 鉴权。支持未设环境变量令牌时通过 `/api/setup/admin-token` 在 WebUI 完成一次性初始化（16–256 个可见 ASCII 字符，写为 `0600` 文件 `DATA_DIR/admin-token` 后永久锁定 409）。OpenList、夸克挂载、Cookie、TMDB 与 Jellyfin 基础接入可通过 `/api/admin/runtime-settings` 写入 `0600` 文件 `DATA_DIR/runtime-settings.json` 并热生效，密钥保持只写不回显；`compose.all-in-one.yml` 通过 `VOD_DEFAULT_PANSOU_URL` 为空配置首次启动自动写入默认 PanSou 节点。所有自动任务、AI、Jellyfin 和破坏性维护仍默认为显式 opt-in；`auto_sync` 已退役，人工单次运行不改变计划。模型 endpoint、主备模型、推理设置和任务设置是 revisioned 数据，凭据继续来自显式环境/文件，改变仅作用于下次任务快照。

工作台预检冻结服务端登记身份；浏览器不得提交任意路径、URL 或命令。作品/季集/参数变化立即作废旧预检；执行仍提交冻结 `preview_id`、revision、幂等 key，并由服务端再次核验。

保留精确文件身份、持久 save intent、library/work 锁、只读 WAL-aware 外部数据库、观看/收藏保护，以及 owner/mode/ACL/xattr 保持的原子元数据替换。保护未知、云写结果不明或枚举不完整时停止修改；不得盲目重试、清空回收站或以旧数据库覆盖后续活动。

未知提交不自动过期。管理员可经转存任务页的只读冻结核验，明确接受重复文件风险后，保留旧 intent 并在独立目录创建唯一恢复候选；重复操作接续同一候选，不能删除旧记录来解锁。原保护、维护与作品锁继续适用，旧对象不自动清理。协议与边界见 `docs/transfer-recovery.md`。

API 与独立 worker 使用同一安装版本、配置和共享数据目录。任务使用固定 ID、有界独立进程和原共享队列，最多两个执行槽；不新增调度器，不与旧 cron 重叠。Sources revision 是搜索快照 fingerprint，只保护节点配置 CAS，不改变媒体、队列、schema 或原有维护锁。

Spider 配置只引用源码审核的 production 规则名称/版本及精确 HTTPS origin；fixture_only 规则不能进入持久配置。生产节点默认关闭，启用须走正式管理 CAS，避免同域重复节点同时请求。搜索维持 7.5 秒绝对预算及最多五槽，按 provider 公平派发；有其它节点待完成时，高分早停需要两个独立配置节点的匹配来源证据。候选或 canary 成功不代表夸克文件身份和播放已通过。

分享画像使用独立 `share_profile_cache.db`（0600/WAL、有界 TTL/LRU），不迁移主库 schema 3，不持久化凭据或分享文件 token。画像与目录浏览允许明确截断，严格转存/审计枚举仍 fail-closed。新增批量/原始文件检查只接受服务端候选 token；画像排序和原生尺寸不能绕过作品、年份、季集、版本及精确 fid 校验，所有画质提示仍 `verified=false`。实现与接口见 `docs/share-profile.md`。

同季分享/画质/目录轨道由 `season_preferences.py` 保存至私密 `season_preferences.json`，不增加主库迁移。混包精确文件选择决定轨道；有效人工偏好与跨源降级前的高清 auto 主源保持优先。历史审计/转存提供季锁兜底，完整证明缺集的锁源沉底。已播且严格匹配的其它集只补本地零空间占位，不整季转存；WebUI 提供三态选集、季锁条、`populate-season`、布尔 `apply_season` 与不打断 job/播放器的静默刷新。协议、边界与回归入口见 `docs/season-consistency.md`。

## 验证与交付

多网盘变更须覆盖共享状态机/owner、自愈、配置 CAS/只写、各原生协议与前端设置；入口为 `tests/test_multi_drive_service.py`、`test_multidrive_selfheal.py`、`test_drive_settings.py`、`test_alipan_drive.py`、`test_p115_drive.py`、`test_cloud189_baidu_drives.py` 和 `web/test/drive-settings.test.tsx`，原夸克/恢复/换源/播放保护回归继续执行。测试只用合成凭据，不为离线测试引入真实账号授权。

驱动插件变更另覆盖 `tests/test_drive_plugin_bundle.py`、接单状态跨进程专项和 `web/test/drive-plugins.test.tsx`；验证只读发现、受信任加载、摘要CAS、排空/卸载、旧generation及外部owner拒绝、统一Bearer，以及前端取消、busy、冲突保留和迟到响应。只写了用例不得标记通过。

修改后运行相关单元/业务回归；前端至少运行 `make web-typecheck web-test web-build web-check` 与 `cd web && npm run lint-format`。浏览器与真实 API/worker 检查见 `CONTRIBUTING.md`。fixture 使用合成凭据、临时状态与合成媒体，不访问真实账号。

同季一致性回归集中于 `tests/test_season_consistency_and_populate.py`、`web/test/cinema-flow.test.tsx` 与 `tests/verify_season_consistency_ui.py`；浏览器同时回归 `verify_share_profile_ui.py`、`verify_ui_phase2.py` 和 `verify_mobile_ui.py`。长列表筛选吸顶与 H5 布局契约及清单见 `docs/filter-mobile-layout.md`，验收结果与历史发行门禁分别记录在 `docs/web-ui-acceptance.md`。

包变更需新建非 editable wheel/sdist 安装验证，以及非 root/只读根/资源受限容器检查。只带项目 wrappers，不捆绑第三方 FFmpeg/jq。未通过的门禁不得记为完成；健康、页面可见、fixture 成功不代表实际云写或播放器验收。

临时工作使用独立任务目录；独有成果归正式仓库并核对后回收临时副本，保留现役依赖、配置和数据。清理遵守部署环境的保留规则。提交、推送、公开发行、生产切换或替换生产 cron 均按当次明确授权与部署文档执行。

运行锁身份保护使用独立的 drive-runtime schema 2（SQLite 仍为 3）。普通复制恢复或旧 schema 2 状态须在全部 API/Worker/旧写者停止后，先用 `quark-vod drives rebind-locks` 只读预检，再以冻结摘要、`--apply --writers-stopped` 显式重绑锁并轮换全部运行代次；保留驱动状态、账号和 owner。不得删标记或在线重建锁。完整步骤见[驱动离线恢复](docs/drive-plugins.md#离线重建锁绑定)。
