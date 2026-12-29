# 网盘驱动插件与热插拔

Quark-VOD 4.0.0 可从管理员维护的本机目录发现并加载网盘驱动。外部驱动继承 `MountedDrive`，与内建五盘共用 `TransferService`、账号配置、保存意图、恢复和删除保护。网盘驱动与[搜索插件](domains/plugins.md)使用不同接口，搜索配置不能安装驱动或执行保存。

插件是以服务进程权限执行的可信 Python 代码，格式、摘要和接口检查不提供沙箱。仅安装已审阅的本机代码；不提供 Web 上传、远程 URL 安装、远程 pip 或自动下载依赖。这里描述源码协议，验证状态以本轮实际报告为准，不代表任何外部驱动或真实账号已经通过保存、删除与播放验收。

## 本机目录与安装

插件目录由 `VOD_DRIVE_PLUGIN_DIR` 指定，默认 `BASE_DIR/drive-plugins`；默认 Compose 的 `BASE_DIR=/data`。也支持 `VOD_ENV_FILE` 中的配置与 `VOD_DRIVE_PLUGIN_DIR_FILE`：后者指向的 UTF-8 文件内容是插件目录的绝对路径。普通变量优先于 `_FILE`，不要同时保留空普通变量；未设置或解析为空时使用默认目录，非法的非空路径会被拒绝。

API 与独立 Worker 必须使用同一安装版本、相同插件目录内容及路径、共享 `DATA_DIR/drive-runtime/`、账号设置和 owner 树。容器部署可将管理员维护的插件根目录只读挂载到两者相同的容器路径，运行状态仍写入原持久数据卷。不要通过改插件目录切换已加载版本。

每个安装包是插件根目录下的一层子目录，**仅含** `manifest.json` 与 `adapter.py`：

```text
drive-plugins/
└── exampledrive-v1/
    ├── manifest.json
    └── adapter.py
```

安装包目录名使用小写字母、数字、下划线或连字符，首字符为字母或数字，最长 64 字符。不得把 README、依赖目录、`__pycache__` 或其他文件放入该目录；依赖由管理员提前安装到 API 与 Worker 的运行环境，插件仅使用绝对 import。

管理员通过宿主文件管理或常规 shell 工具放置审阅后的两个文件，再在 WebUI 选择「重新发现驱动」。应用没有安装文件的专用 CLI 子命令。目录尚不存在时返回空候选，不自动建目录、下载代码或加载驱动。

插件根、安装包和文件须由 root 或服务运行用户拥有，不能被组或其他用户写入。路径各级拒绝符号链接；文件必须是单硬链接普通文件，拒绝 FIFO、设备和读取期间变化的对象。root 拥有的 sticky 祖先目录可按实现接受。可采用目录 `0755`、源码 `0644` 或仅服务用户可读的更严格权限；容器 UID `10001` 必须实际可读。

扫描最多 64 个安装包；每个 manifest 上限 16 KiB，adapter 上限 512 KiB。扫描会检查 JSON、Python 语法树、文件身份与摘要，**不 import、执行或实例化 adapter**。无效安装包显示为发现错误，不能点击加载。

## Manifest 与适配器接口

### 公共导入与旧包兼容

新驱动在支持[公共插件 API](../apps/server/src/quark_vod/plugin_api.py) 的服务端使用以下导入。清单仍声明 `api_version=1`。

```python
from quark_vod.plugin_api import MountedDrive, TransferNotReady, complete_page, parse_share, safe_name
```

公共导出以 `plugin_api.__all__` 为准，包括 `Drive`、`DrivePaths`、`DriveHttp`、分享解析与驱动异常。加载器与适配器使用同一组类型和租约。搜索提供方仍使用 [`quark_vod.search` 入口](domains/plugins.md#管理与可信-python-插件)。

从 v4.0.0 升级时保留原包字节。当前源码继续支持 `quark_vod.drive_common.MountedDrive`、`quark_vod.drive_protocol` 的协议类型、`quark_vod.drives` 的分享解析与类型、`quark_vod.transfer_runtime` 的异常。旧版发行镜像没有新导入路径。修改旧包的 import 也会改变实现摘要，导致原任务无法通过归属核验。内部注册表、数据库、配置和缓存不属于插件 API。

### 清单与能力

以下是结构示例，`.invalid` 域名仅作占位，需要配套实现和协议验收：

```json
{
  "schema": 1,
  "api_version": 1,
  "id": "exampledrive",
  "name": "示例网盘",
  "version": "1.0.0",
  "share_hosts": ["pan.example.invalid"],
  "api_hosts": ["api.example.invalid"],
  "share_prefix": "/s/",
  "entry": "adapter:ExampleDrive",
  "fields": {
    "access_token": {
      "label": "访问令牌",
      "secret": true,
      "help": "只写原生账号凭据。"
    }
  },
  "capabilities": ["inspect"]
}
```

`schema`、`api_version` 当前均为整数 1；`version` 是三段数字版本。驱动 ID 为 2–32 字符，以小写字母开头，仅用小写字母、数字、下划线和连字符，不得复用内建 ID。未知 manifest 字段、重复 JSON 键、重复能力和不合法字段被拒绝。可选 `pansou_type` 声明上游类型名；实际 PanSou 服务也必须支持该类型。

`share_hosts` 与 `api_hosts` 各为最多 16 个规范小写域名，不接受 URL、IP、端口或内建分享域及其上下级域；加载时还检查与其他登记驱动的分享域重叠。`share_prefix` 仅支持 `/s/` 或 `/t/`，分享 ID 与提取码继续通过公共注册表校验。

`fields` 最多 32 项，每项包含 `label`、布尔 `secret` 与 `help`。账号 ID、原生点播根和 OpenList 读写路径等公共配置由系统提供；秘密字段只写，不能由响应回填。加载后配置页可列出扩展字段，账号仍默认关闭，需要单独配置并显式启用。

`entry` 只接受 `adapter:类名`。类必须定义于当前 `adapter.py`、继承 `MountedDrive`，`drive_id` 与 manifest ID 一致；类的 `hosts` 与 `api_hosts` 顺序一致，`credential_fields` 集合与 manifest 的秘密字段一致。声明能力对应的方法必须为可调用的同步实例方法，满足加载器检查的签名：

| 能力 | 需要实现的方法 |
| --- | --- |
| `inspect` | `resolve_share`、`list_share_children` |
| `save` | 分享检查方法，以及 `prepare_save`、`check_write_ready`、`check_capacity`、`list_folder`、`create_folder`、`submit_save`、`wait_task`、`rename_file` |
| `resume` | `check_write_ready`、`list_folder`、`wait_task`、`rename_file` |
| `playback` | `check_write_ready`、`list_folder`，其余路径和播放桥接继承公共实现 |
| `remove` | `check_write_ready`、`list_folder`、`remove_file` |

精确签名与校验以 [drive_plugin_bundle.py](../apps/server/src/quark_vod/engine/drives/drive_plugin_bundle.py)、[Drive 协议](../apps/server/src/quark_vod/engine/drives/drive_protocol.py)和 [MountedDrive](../apps/server/src/quark_vod/engine/drives/drive_common.py) 为准。文件枚举返回标准原生文件记录，必须证明完整枚举；未知提交只核验原任务或精确目标，不能在 adapter 内复制选集、业务锁、数据库意图或自动重试云写。

安装包摘要为规范化 manifest 与 `adapter.py` 原始字节的 SHA-256。加载时重新读取文件并比对发现时的摘要；文件变化后须重新发现并核对，不能仅凭版本号继续加载。加载执行 Python 并校验类，但不自动启用账号或提交媒体。已登记为 active 的插件在其他进程或重启后的首次使用时，会按同一登记摘要导入；它使用此前管理员明确加载的授权，不在扫描时执行。

## 接单状态与账号启用

内建五盘也使用相同的接单门禁，初始状态为 `active`；阿里、115、天翼、百度的账号 `enabled` 仍默认 false。外部驱动初次只是候选，显式加载后才登记为 active，账号设置仍需单独启用。

| 接单状态 | 新操作 | 后续动作 |
| --- | --- | --- |
| `active` | 账号与能力检查通过后接收操作 | `drain` 停止接单 |
| `draining` | 停止接收新操作，已取得租约的操作继续 | `resume` 恢复接单；空闲后 `unload` |
| `unloaded` | 拒绝通过该驱动执行 | `load` 加载内建驱动或已发现的外部版本 |

`busy` 是状态读取时是否有进程持有该驱动的操作锁，表示正在执行的应用网盘调用；它不统计物理播放器连接，也不枚举全部云端异步任务。WebUI 在停止接单且 busy 时只提供手动刷新，不强杀、不自动提交卸载。服务端 `resume` 可取消 draining；它不会取消正在执行的操作。

在「配置与集成 → 网盘驱动」查看状态和能力。停止接单需确认对象，卸载需危险确认，原数据和凭据继续保留。外部版本从已发现列表加载；内建已卸载驱动使用原行的加载入口。更换版本须先停止接单、等操作空闲、卸载，再加载新候选。

### 播放请求与已有链接

`/media/{transfer_id}` 与绑定 `transfer_id` 的 `/clean` 每次新 HEAD/Range 都重新取得片库共享租约和驱动租约，核验已发布记录、持久 owner、驱动代次和媒体版本 `v`。后者的 URL 还须对应当前播放挂载路径。租约覆盖到首个上游响应打开。等待共享点播结果和读取就绪缓存也都要重新核验。

`/clean` 的旧链接与独立下载 URL 没有任务关联，继续使用原有同源 OpenList 主机/下载路径白名单，不因卸载某个驱动撤销。已经打开、只继续读取主机 URL 的字节流可以继续；服务外的 OpenList 直链也不能由此撤回。停止接单与卸载控制后续网盘调用，不是全盘媒体授权撤销，也不承诺终止当前视频。

## 管理 API 与并发保护

接口统一要求管理员 Bearer：

| 接口 | 请求与返回 |
| --- | --- |
| `GET /api/admin/drive-plugins` | 返回 `revision`、`plugins`、`candidates`、`errors`；重新发现本机目录，不执行插件代码 |
| `PUT /api/admin/drive-plugins/{id}` | 提交当前整数 `revision` 与 `action`，成功返回同结构的新清单 |

`plugins` 中每项含 `id/name/version/origin/state/busy/capabilities`，`origin` 为 `builtin` 或 `plugin`；候选含 `bundle/digest/manifest`。外部加载还须携带该候选的 `bundle` 和 `digest`：

```json
{
  "revision": 0,
  "action": "load",
  "bundle": "exampledrive-v1",
  "digest": "<GET 返回的 64 位摘要>"
}
```

将示例 revision 和 digest 换成刚读取的值。内建 `load` 以及 `drain/unload/resume` 只提交 `revision/action`，不能附带安装包字段。未卸载的版本不能直接 load，新版本改变分享域、API 域、分享前缀或账号字段协议时须使用新的驱动 ID。

状态 revision 使用跨进程原子 CAS；冲突或无法核验的结果保留当前清单和操作对象，不能自动重提。WebUI 通过页面 scope 隔离迟到响应，同步门禁阻止重复点击；重新发现需显式确认放弃保留的操作对象，再核对当前状态。发现不修改账号配置，成功状态变更后父页面按原草稿保护流程刷新配置。

## 跨进程租约、版本与旧任务

首次接单或状态变更同时保存私密初始化标记 `DATA_DIR/.drive-runtime-initialized`。运行登记位于 `DATA_DIR/drive-runtime/plugins.json`，运行文件 schema 为 2，与 SQLite 主库版本独立。文件使用 0600、原子替换及稳定控制锁；`gates` 记录控制锁与每盘操作锁的设备号和 inode。已初始化后状态文件或目录缺失、已登记锁丢失或被替换，都停止接单并返回 503；不会创建另一个锁来把仍持有旧文件描述符的操作误判为空闲。首次只读发现不会创建运行目录或标记。

API、Worker 和后台恢复共享同一运行状态及每盘 flock。接单检查与停止接单在同一控制锁内串行，接受后的完整业务操作持有共享租约。卸载要求驱动已停止接单且所有在途租约结束；每次 load 生成新的 generation。`LeasedOperations` 在服务和适配器公开方法调用时核验代次，旧实例和提前取得的方法不能绕过门禁。卸载释放本进程的导入缓存，其他进程中的旧引用仍由持久代次阻断。

外部驱动 owner 绑定账号、原生盘、根目录、挂载映射和 adapter 实现摘要；新提交另存父目录摘要 `destination`，目标回读后保存 `object` 证据。generation 仅用于运行时接单，不写入 owner。同摘要重新加载可在绑定仍一致时接续原任务，新摘要不能自动接管旧记录。升级前保留原驱动包，需要恢复旧任务时先停单、排空、卸载，再加载原摘要。不能修改或删除 owner 来解锁；跨盘换源和同盘多账号池仍不支持。

主程序启动不读取网盘运行状态来注册内建驱动，因此坏状态仍允许启动管理 API 并返回受鉴权保护的 503 诊断；驱动执行继续停止，不回退默认账号。

## 备份、回滚与验证

在停止全部共享写者的窗口保留：

- SQLite 的 WAL-aware 一致快照、`drive-settings.json` 与其他私密配置、外部凭据来源。
- 完整 `drive-owners/`、`drive-runtime/` 树及 `.drive-runtime-initialized` 标记，保持属主和权限；不要删除运行状态使已停用驱动恢复默认接单。
- 已登记的各版本 `manifest.json` 和 `adapter.py`，插件目录、实际状态库绝对路径、账号与挂载对应清单。安装包是独有源码，必须归正式维护位置后才能清理临时副本。

恢复或回滚前核对完整状态、安装包摘要和 owner。运行目录普通复制、tar 解包或跨卷恢复会改变锁的设备号/inode，不能直接作为可接单状态启动。旧 schema 1 也不在线猜测迁移；两种情况通过下述离线命令处理。恢复时还需核验目标版本是否支持外部驱动；状态库绝对路径改变还需按[多盘恢复边界](domains/multi-drive.md#分发隔离与-owner-sidecar)核验 owner 存放位置，不能只恢复 SQLite。

### 离线重建锁绑定

先停止全部 API、Worker、cron 和其他旧写者，再复制完整恢复集。只有管理员实际停止这些进程后才可使用 `--writers-stopped`；检查 flock 不能证明持有已删除 inode 的旧进程已经退出。

默认预检不创建目录、标记或锁，也不修改状态：

```sh
quark-vod drives --data-dir /path/to/base rebind-locks
```

核对输出的 `source_sha256`、源 schema/revision、目标 schema、缺锁数和将更换的代次数，然后使用刚读取的摘要显式应用：

```sh
quark-vod drives --data-dir /path/to/base rebind-locks \
  --apply --writers-stopped --expected-sha256 <source_sha256>
```

`--data-dir` 与服务 CLI 相同，指定 BASE_DIR；通过 `--env` 或环境覆盖 DATA_DIR 时须与服务启动配置一致。应用前再次核对源摘要、目录身份、现存锁是否空闲和普通私密文件权限；缺锁仅在显式应用时创建。坏 JSON、缺状态、缺失或损坏标记以及异常锁均拒绝修复，须恢复完整备份后再预检。

命令将 schema 1/2 转为当前 schema 2，重新绑定控制锁和各盘锁，提高 revision，并为所有已登记驱动和原隐式内建驱动发新 generation。active/draining/unloaded、manifest、实现摘要、账号设置与 owner 均保留；不会加载代码、转存、删除或将卸载驱动自动启用。完成后再启动同版本 API/Worker，重新读取状态和配置。修复中的源 CAS 冲突必须重新预检，不自动重提。

加载器专项见 `apps/server/tests/test_drive_plugin_bundle.py`；生命周期、跨进程排空、旧实例与账号绑定、管理 API 鉴权及 CAS 见 `apps/server/tests/test_drive_hotplug.py`。播放发布、缓存和 Range 门禁见 `apps/server/tests/test_drive_hotplug_playback.py`；本轮状态/入口/跨会话缓存回归见 `apps/server/tests/test_drive_review_state.py`、`apps/server/tests/test_drive_review_entries.py`、`apps/server/tests/test_drive_review_cache.py`，离线恢复见 `apps/server/tests/test_drive_runtime_maintenance.py`。后台查包与只读抽样见 `apps/server/tests/test_drive_hotplug_automation.py`、`apps/server/tests/test_drive_hotplug_canary.py`。前端与真实浏览器交互分别见 `apps/admin/test/drive-plugins.test.tsx`、`tests/e2e/verify_drive_plugins_ui.py`。测试使用临时目录、合成代码与凭据，整批验收需分别记录实际执行结果。真实账号的只读目录、单文件保存、未知结果恢复、精确删除、OpenList 字节读取和设备播放须逐驱动另行验收。
