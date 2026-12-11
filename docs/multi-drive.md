# 多网盘公共流程与驱动边界

Quark-VOD 使用一套 `TransferService`，由各网盘适配器提供底层授权、分享、文件与任务操作。当前源码包含夸克，以及阿里云盘、115、天翼云盘、百度网盘四个新增的原生协议适配器。四个新增网盘默认禁用，须逐盘配置、显式启用；注册了能力不代表账号或真实播放已经验收。

本轮新增适配器使用合成凭据、注入 HTTP transport 和临时状态完成协议及公共流程验证，尚无真实账号云写、删除或设备播放验收。测试和部署结果以整批验收记录为准。

外部网盘可通过管理员本机安装包扩展，并与内建五盘使用相同接单门禁；驱动加载和账号启用分别管理。详见[网盘驱动插件与热插拔](drive-plugins.md)。

## 当前适配范围

| 网盘 | 标识 | 适配方式与授权 | 恢复方式 |
| --- | --- | --- | --- |
| 夸克 | `quark` | 原有 Cookie/scout 及可选官方 OAuth/Open API | 持久任务 ID 与精确目标核验 |
| 阿里云盘 | `alipan` | 原生 refresh token、真实账号核验及设备签名；不是 Open OAuth 分享接口 | 原生异步任务与精确目标核验 |
| 115 | `p115` | 官方 Open API 操作自有文件，网页 Cookie 读取和接收分享 | 无分享接收任务查询；结果未知时只查原目标 |
| 天翼云盘 | `cloud189` | 已登录网页 Cookie、原生分享和文件接口 | `SHARE_SAVE` / `DELETE` 批任务及精确目标核验 |
| 百度网盘 | `baidu` | 已登录网页 Cookie，动态取得账号及操作令牌 | 分享异步任务及精确原生路径核验 |

所有适配器均提供分享检查、单文件保存、恢复、OpenList 播放和精确叶子清理。这里的“提供”描述源码实现范围；账号权限、会员限制、风控、网盘接口变化和真实播放仍须分别验收。每个 provider 当前只配置一个账号，不提供同盘多账号池或跨账号自动切换。

## 唯一公共状态机

| 层 | 文件 | 职责 |
| --- | --- | --- |
| 公共协调 | `server.py`、`replacement.py`、`transfer_recovery.py` | 按分享或持久记录选服务、播放并发合并、人工恢复、换源 journal 与发布 receipt |
| 公共转存 | `transfer.py:TransferService` | 枚举预算和完整性、作品/季集/版本选择、锁、持久保存意图、恢复、完成入库与清理入队 |
| 公共运行状态 | `transfer_runtime.py` | 异常类型、请求预算、媒体识别与受限目录缓存 |
| 底层协议 | `drive_protocol.py:Drive`、`DrivePaths` | 账号范围、分享 session、原生对象、提交/查询、路径转换、播放与删除 |
| 原生公共实现 | `drive_common.py:MountedDrive/DriveHttp` | 固定 HTTPS 主机、禁止重定向/云写重试、受限 HTTP、OpenList 路径映射及精确目录操作 |
| 网盘适配 | `quark_drive.py`、`alipan_drive.py`、`p115_drive.py`、`cloud189_drive.py`、`baidu_drive.py` | 各网盘的真实授权、账号核验、分页和原生文件/任务协议 |
| 注册与门禁 | `drives.py` | 严格分享解析、`ShareRef`、能力声明、工厂、启用检查与按持久类型分发 |
| 插件与接单 | `drive_plugin_bundle.py`、`drive_plugins.py` | 本机可信安装包、只读发现、摘要加载、共享运行状态与排空租约 |
| 私密配置与绑定 | `drive_settings.py`、`drive_owners.py` | CAS 配置、只写凭据、原生任务的持久账号/根目录绑定 |
| 旧存储桥接 | `backends.py:RemoteStore/OpenListStore` | 夸克兼容存储接口，不代替网盘分享协议 |

`QuarkTransfer(openlist_client=None, *, storage=None)` 仍是兼容入口，内部组合公共 `TransferService` 与 `QuarkDrive`；新增适配器通过 `TransferService(drive)` 调用同一实现。作品身份、选集、季锁、保存意图、人工恢复与换源业务不在各适配器中复制。

搜索中规范化夸克链接使用原有严格域名/路径解析，不为每条夸克链接读取原生网盘配置。
原生账号的一次有效配置求值只读取一份 provider 字段清单，字段默认值和校验复用该清单；
不缓存到下一次调用。真正查包、转存和播放仍重新检查当前驱动状态、账号、代次及 owner。
这避免大量搜索链接耗尽 7.5 秒预算，不放宽禁用盘、路径重叠、私密配置损坏或云写门禁。

## 驱动加载与账号启用

网盘驱动可从管理员维护的本机目录发现并显式加载。安装包仅含 `manifest.json` 与 `adapter.py`，使用版本化 `api_version=1` 的可信 Python 接口；发现只读文件、校验语法和摘要，不执行代码。加载复用公共 `MountedDrive` / `TransferService`，不引入第二套保存、恢复或换源状态机。安装、权限、manifest 和限制见[网盘驱动插件](drive-plugins.md)。

「配置与集成 → 网盘驱动」管理 `active → draining → unloaded`，空闲后才能卸载；`resume` 可恢复接单。内建五盘初始 active 也受同一门禁，四个新增账号的 `enabled=false` 是独立配置，加载驱动不会自动启用账号。外部驱动初始仅为候选，显式 load 后才登记，仍需配置账号、点播根和 OpenList 映射。

`GET /api/admin/drive-plugins` 重新发现目录并返回清单、revision 与 busy；`PUT /api/admin/drive-plugins/{id}` 以 revision CAS 提交 load/drain/unload/resume，外部 load 还携带候选 bundle/digest。这些接口使用统一 Bearer，WebUI 的发现与查看不提交写请求，冲突保留可审清单。

API 与 Worker 共享 `DATA_DIR/drive-runtime/plugins.json`（schema 2、`0600`）和每盘 `flock` 租约，drain 后旧操作继续，新操作停止；busy 只反映正在执行的网盘调用，不统计播放器连接。load 创建新 generation，旧实例不能接管新 generation。插件根由 `VOD_DRIVE_PLUGIN_DIR` 或 `_FILE` 指定，默认 `BASE_DIR/drive-plugins`，两进程须看到相同文件和共享运行状态。

`/media` 的新 HEAD/Range 与携带 `transfer_id/v` 的 VOD `/clean` 请求重核验驱动代次和 owner。没有任务关联的旧/独立 `/clean` 仍保留原主机白名单能力，已打开的主机字节流与外部 OpenList 直链不会被卸载撤回；不能把驱动卸载当作全盘媒体授权撤销。详见[播放边界](drive-plugins.md#播放请求与已有链接)。

## 配置、API 与凭据

WebUI「配置与集成」中的「其他网盘」分别编辑四个新增网盘。先在 OpenList 挂载同一真实账号，配置已有点播目录和写/读映射，再显式启用。保存不会转存或删除文件；只读检测核验账号与原生点播目录，不替代实际保存和播放器验收。阿里检测可能交换/轮换授权并登记设备会话，但不保存媒体。

| 管理 API | 行为 |
| --- | --- |
| `GET /api/admin/drives` | 返回 revision、非秘密值、字段定义和凭据是否已配置；不返回凭据 |
| `PUT /api/admin/drives/{drive_id}` | 携带当前 revision，保存该网盘的 `values`、布尔 `enabled` 和可选 `clear_secrets` |
| `POST /api/admin/drives/{drive_id}/test` | 对已启用的配置执行账号与原生目录核验 |

这些接口统一使用管理 Bearer 鉴权。配置存入 `DATA_DIR/drive-settings.json`，文件 schema 为 1，使用跨进程锁、`0600` 权限、原子替换和 CAS；它不迁移 SQLite schema 3。revision 不匹配返回 409，浏览器保留非秘密草稿。凭据留空保留旧值，移除必须显式提交 `clear_secrets`；新凭据提交即清空输入，成功或失败都不从响应回填秘密。损坏、权限异常或不合法配置停止执行，不回退成已启用旧状态。

环境配置前缀为 `VOD_DRIVE_<ID>_`，`ID` 使用 `ALIPAN`、`P115`、`CLOUD189` 或 `BAIDU`：

- 公共字段：`ENABLED`、`ACCOUNT_ID`、`ROOT_ID`、`WRITE_MOUNT`、`WRITE_ROOT`、`PLAY_MOUNT`、`PLAY_ROOT`。
- 阿里字段：`REFRESH_TOKEN`、`DRIVE_ID`，可选 `DEVICE_ID`、`APP_ID`。
- 115 字段：`ACCESS_TOKEN`、`COOKIE`。
- 天翼和百度字段：`COOKIE`。百度操作令牌由账号接口动态取得，无需手工填写 `BDSTOKEN`。

`ENABLED` 默认 false，通过普通环境变量设置；其余字符串字段支持对应 `_FILE` 来源，例如 `VOD_DRIVE_ALIPAN_REFRESH_TOKEN_FILE`。普通变量即使为空也优先于 `_FILE`。私密设置中已经保存的值覆盖环境值，API 与 worker 必须看到相同环境和共享私密目录。真实凭据不得进入示例、版本库、日志或验收材料。

阿里原生授权会轮换 refresh token。配置工厂仅在真实账号核验后、私密文件仍保存相同旧值时 CAS 写入新值，不覆盖用户刚更新的授权，也不增加公开 revision。其他存活进程可接续同一稳定账号/盘/目录配置中的轮换值。只有环境或外部 secret file 的凭据是只读来源，不会自动写回该来源或创建应用配置；进程内可使用新值，运维必须更新来源并协调相关进程重启。CAS 不能保证上游允许多个进程同时交换同一旧 token。完整限制见[阿里云盘](providers/alipan.md)。

## 原生目录与 OpenList 映射

`root_id` 代表网盘原生点播根目录；`write_root` 是同一目录在 OpenList 写挂载中的完整路径，`play_root` 是播放器读挂载中的同一目录。原生授权和 OpenList 必须使用同一账号；路径配置无法代替管理员对实际挂载的核实。只读检测通过不证明 OpenList 的读挂载与原生目录确实对应。

阿里、115、天翼使用原生目录 ID。百度 `root_id` 必须是网盘内已存在的规范绝对目录路径，例如 `/点播`，不是数字 fs_id，也不是 `/百度网盘/点播` 这样的 OpenList 路径。百度保存只接受根目录下直接的 `vod_…` 槽位，拒绝 `..`、多级目录和非规范路径，并经 `folder_id` 回读确认虚拟路径与原生目标一致。

`DrivePaths` 统一写挂载、读挂载和点播根目录；公共层在读取/删除前检查范围。启用网盘间的读写点播根目录不能相同、互相包含或与夸克根目录重叠。检测到跨盘路径归属歧义时，清理和自愈保留原状态。不得把调整挂载路径当作迁移旧记录的方法。

## 分发、隔离与 owner sidecar

新任务按分享域名分发，已保存播放、恢复、清理、自愈和强制重置按持久 `pan_type` 分发。历史空类型仅兼容夸克；未知类型、未启用网盘或未声明能力拒绝执行。任务的分享类型必须与持久记录一致，不以当前配置重新解释旧文件。

分享隔离键包含网盘、分享 ID 与提取码摘要；目录缓存和确认记忆再按账号范围隔离。提取码不进入规范 URL，也不出现在 `ShareRef` 的 repr 中。新增网盘保存槽位包含网盘和稳定账号范围，夸克保留原槽位算法以兼容历史文件；同名 ID/FID 不跨网盘复用。

四个新增原生驱动的任务绑定保存在 `DATA_DIR/drive-owners/<数据库路径摘要>/<transfer-id>.json`。内容为网盘标识、稳定账号摘要、原生内部盘、原生根目录及读写挂载/根目录；外部驱动另绑定实现摘要，使用私密原子 sidecar，不改变主库。后续读取、恢复和清理必须匹配原绑定；有远端对象或未决 intent 的记录缺失绑定时停止，不根据当前账号补认领。账号/根目录改变后，旧任务保留原绑定，不能自动接管或删除。外部驱动更新为新摘要后也不能自动接管旧任务；重新加载原安装包和摘要、保持原账号与路径时可恢复原绑定，运行 generation 不代替持久 owner。

升级与备份必须同时保留状态库的 WAL-aware 快照、`drive-settings.json`、整个 `drive-owners/` 与 `drive-runtime/`，正式维护的原插件安装包，以及原有私密设置、凭据来源和 STRM/NFO。绑定目录使用 `STATE_DB` 绝对路径的摘要，恢复时须保留该路径与数据目录关系；只复制主库、遗漏 sidecar 或改数据库路径会阻断旧任务。不得删除绑定来解除保护，不得用旧整库覆盖新用户活动；停机迁移先核对原始账号、目录与全部绑定。

## 未知提交、删除与换源

云写前由公共层持久化 intent。适配器保存前重新读取所选文件原父目录，核对原生 ID、名称、大小和类型；百度、天翼同时拒绝同名歧义。只提交一个文件，不把整包转存或自动改名作为兜底。

超时、缺任务 ID、未知任务状态、鉴权和分页异常都不能证明未受理或目标不存在。恢复只查原任务与精确目标，不自动重发云写。115 没有分享接收任务查询协议，不制造任务 ID；百度没有返回任务 ID 时也继续核验原目标。天翼完成状态必须同时有明确合法的失败计数，缺失时保持 unknown。仅明确未受理的 `SaveRejected` 或已证实终态失败才进入可重试分支。人工隔离恢复保留旧 intent 并创建独立候选。

同盘换源沿用公共 journal/receipt：新源核验并激活成功后，才按旧记录网盘清理精确旧叶子。跨盘换源仍明确拒绝，不能借新适配器绕过。过期清理按所属驱动、owner 和保护执行；容量读取由各适配器提供，夸克专用配额扫描/治理和外挂字幕等尚未扩展为通用能力。不操作回收站清空。

## 验证与接入限制

共享流程回归入口为 `tests/test_multi_drive_service.py`、`tests/test_multidrive_selfheal.py`、`tests/test_drive_settings.py`、`tests/test_drive_admin_api.py`；原生协议见 `tests/test_alipan_drive.py`、`tests/test_p115_drive.py`、`tests/test_cloud189_baidu_drives.py`，原生驱动与真实私密配置、临时 SQLite 的端到端离线生命周期见 `tests/test_native_drive_lifecycle.py`，覆盖保存、跨 worker 恢复、按盘播放、精确删除和 owner 变化/缺失拒绝；前端见 `web/test/drive-settings.test.tsx` 和真实 Chromium 的 `tests/verify_drive_settings_ui.py`。原夸克、恢复、换源、播放与保护回归继续执行。共享环境模块按独立进程运行，fixture 不访问真实账号。

插件格式与接单协议见[网盘驱动插件](drive-plugins.md)，相应加载、排空、跨进程租约和外部 owner 摘要回归须对应当前源码执行，不能沿用历史通过数。

协议说明分别见[阿里云盘](providers/alipan.md)、[115](providers/p115.md)、[天翼](providers/cloud189.md)、[百度](providers/baidu.md)。搜索只接收能够通过相应启用/能力门禁的候选；某节点自身仍可能仅提供夸克结果。真实账号授权、只读目录、单文件保存、未知结果恢复、精确删除、OpenList 映射和物理播放器播放须逐盘另行验收。源码与 fixture 完成不能写作生产已切换。

驱动运行状态的恢复还须保留 `DATA_DIR/.drive-runtime-initialized` 私密初始化标记。已初始化后若 `drive-runtime/plugins.json` 或运行目录缺失，服务停止接单；不要删除标记来恢复默认状态。参见 `docs/drive-plugins.md`。

运行锁身份保护使用独立的 drive-runtime schema 2（SQLite 仍为 3）。普通复制恢复或旧 schema 2 状态须在全部 API/Worker/旧写者停止后，先用 `quark-vod drives rebind-locks` 只读预检，再以冻结摘要、`--apply --writers-stopped` 显式重绑锁并轮换全部运行代次；保留驱动状态、账号和 owner。不得删标记或在线重建锁。完整步骤见[驱动离线恢复](drive-plugins.md#离线重建锁绑定)。

配置冲突时可显式读取最新版本并保留本行草稿，对照服务器当前值后人工合并保存。各行草稿保留自身读取版本，其他行的读取或保存不会自动升级旧草稿的 CAS；保存、检测、重读在本页串行，插件变更不会中断正在提交的账号设置。
