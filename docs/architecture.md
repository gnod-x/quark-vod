# 系统架构说明

Quark-VOD 由单 ASGI worker 的 FastAPI 核心服务、可选独立自动化 worker、共享 SQLite/私密数据目录及同源 WebUI 组成。网盘执行复用一套 `TransferService`，底层包含夸克及阿里云盘、115、天翼、百度四个新增原生协议适配器。新增网盘默认关闭，按真实账号、原生目录和 OpenList 映射配置后显式启用；账号与真实云写/播放仍须独立验收。

API 负责发现、点播协调、状态与播放入口；独立 worker 执行包内影院和维护任务，共享原队列与最多两个执行槽，不由 API 隐式启动。OpenList 提供同账号挂载映射和直链，不能代替各网盘的分享授权、精确保存和任务协议。

```mermaid
flowchart LR
    Client[客户端 / 播放器] --> API[FastAPI 单 ASGI worker]
    API --> Search[搜索注册表 / 启用网盘候选]
    API --> Owner[ASGI lifespan 持有 Playback]
    Owner --> Resolve[播放 / 换源 / 恢复协调]
    Resolve --> Ledger[TransferLedger / 转存写事务]
    Ledger --> State[SQLite schema 5]
    Device[设备 SDK] --> Browse[只读设备 API]
    Browse -->|已存记录分页| State
    Resolve --> Registry[分享或持久 pan_type 分发]
    Registry --> Admission[共享接单状态 / 每盘租约]
    Admission --> Transfer[唯一 TransferService]
    Plugins[管理员本机驱动安装包] --> Admission
    Transfer --> Confirm[SaveConfirmation / 提交与接续]
    Confirm --> Owners[私密 owner / 账号、父目录与目标对象]
    Confirm --> Ledger
    Transfer --> Driver[Drive / DrivePaths]
    Driver --> Quark[QuarkDrive]
    Driver --> Native[Alipan / P115 / Cloud189 / Baidu]
    Driver --> External[受信任外部 MountedDrive]
    Native --> HTTP[共享受限 HTTP 与原生目录操作]
    Quark --> OpenList[OpenList 同账号读写挂载]
    Native --> OpenList
    Resolve --> Ready[读取就绪 / 有界 Range]
    Ready --> OpenList
    Resolve --> STRM[可选 STRM 映射]
    Worker[独立追更 worker] --> Library[影院入库与通知]
    Worker --> Maintenance[清理 / 自愈]
    Maintenance --> Ledger
    API --> Library
    Library --> STRM
    Library --> Jellyfin[可选 Jellyfin]
    Jellyfin --> STRM
    Settings[私密 CAS 配置 / 默认禁用] --> Registry
```

## 按职责阅读

| 问题 | 组件与依据 |
| --- | --- |
| 分享由哪个账号和驱动处理？ | [驱动准入与归属](architecture/drives.md) · [各盘协议](domains/multi-drive.md) |
| 谁能更新保存意图、换源与清理队列？ | [状态与账本](architecture/storage.md) · [失败恢复](domains/transfer-recovery.md) |
| 设备怎样翻页和恢复原选择？ | [片库索引与游标](architecture/storage.md#设备片库) · [设备操作日志](../packages/sdk/README.md#操作恢复) |
| 谁持有客户端、缓存和媒体流？ | [应用生命周期与播放模式](architecture/playback.md) |
| 设置、维护和容器如何协作？ | [运行与部署](architecture/runtime.md) |
| 工作台和 API 如何分工？ | [Web 边界](architecture/web.md) · [页面行为](web/page-behavior.md) |

[设计取舍](development/decisions.md)解释模块边界的原因。[跨平台目标](roadmap/client-architecture.md)描述未来的客户端，不是上图的部署前提。

## Python 模块依赖

在仓库根目录运行 `python -BI apps/server/tests/test_layer_architecture.py`。它也随 `make test` 逐文件执行。[导入图](../apps/server/tests/import_graph.py)静态解析整个 `quark_vod` 包，包括函数内导入、相对导入、别名和固定的影院、工作台、宿主任务分发表。无法解析的动态导入会报错。包和实际存在的子模块分别计边，传递可达数包括入口自身。

- [架构测试](../apps/server/tests/test_layer_architecture.py)禁止模块环、自环，以及低层到高层的直接和间接依赖。层序从低到高为 `domain`、`infrastructure`、`integrations`、`engine`、`application`、`workers`、`api`。`domain` 只导入标准库和本层。
- 模块行数守卫只统计 `apps/server/src/quark_vod/` 下的 Python 源文件，包含注释与空行。自动化、资源身份和[状态库](architecture/storage.md)三个入口各限 450 行。架构测试逐文件记录拆分前超过 600 行的遗留模块上限，缩短后同步下调，拆分后移除旧条目。其他模块各限 700 行。
- [模块入口守卫](../apps/server/tests/module_entries.py)扫描服务端、部署、测试和工具中的 `python -m quark_vod…` 命令，检查目标模块、顶层入口和依赖层序。包入口使用 `__main__.py`。支持 shell 反斜杠续行和 Python 多行 argv。模块名可以来自字面量、条件分支或跨模块导入的常量和字面量映射。无法静态枚举的目标会报错。固定任务 ID 同步检查配置表与执行表，以及每个任务实际调用的函数。
- `integrations/strm/strm_manager.py` 只依赖领域、基础设施与标准库。影院宿主适配代码在 `integrations/hometheater/`，追更和节目协调在 `application/automation/`，任务分发和执行在 `workers/`。生产代码直接引用各层的规范实现。
- 选片和转存共用[目录检查与选片](../apps/server/src/quark_vod/engine/transfer/share_inspection.py)，都不加载搜索矩阵。选片不导入保存确认、换源日志、删除或 STRM 激活流程。选片和转存入口的传递可达模块上限分别为 **70 和 79**，均包含入口自身。两条链共用 [NFO 读取器](../apps/server/src/quark_vod/infrastructure/library/work_metadata.py)构造作品与分集上下文，直接使用领域层的画质判断和排序逻辑。
- [路径映射](../apps/server/src/quark_vod/domain/drive_paths.py)、[转存状态与回读](../apps/server/src/quark_vod/domain/transfer_state.py)、[候选排序](../apps/server/src/quark_vod/domain/candidate_rules.py)、[画质证据](../apps/server/src/quark_vod/domain/media_quality.py)、[季集标记](../apps/server/src/quark_vod/domain/season_coverage.py)和[资源身份规则](../apps/server/src/quark_vod/domain/source_identity_rules.py)接收调用方提供的数据并返回判定。驱动、账本和应用层仍负责读取配置、执行网络请求与发布状态。

## 一次点播如何执行

1. 搜索产生候选。查包、审计和保存共用[作品与分集核验](domains/source-identity.md)，排序分数不替代身份判断。
2. 新请求按分享选驱动，已存任务按持久网盘类型和归属恢复。发起保存前记录意图；结果未知时核对原目标，不能直接再提交一次。
3. 目标回读通过后，[账本](architecture/storage.md#转存账本)在同一事务中保存结果和到期计划。记录已保存不等于播放就绪。
4. [播放协调器](architecture/playback.md)复核对象和可读性。独立模式不改写 STRM；Jellyfin 模式还要核对映射与收录。

## 追更与媒体库

[独立 worker](domains/automation.md)消费共享队列，复用选片与点播能力。追更保存的扫描位置只用于继续查找，不授权写入；同日中断按[已确认的阶段](domains/automation.md#同日续跑)恢复。

[自动化入口](../apps/server/src/quark_vod/application/automation/vod_automation.py)保留原有调用签名，分别调用待上架、片源证据、追更交付、幽灵归档、画质升级和日报模块。[AutomationDeps](../apps/server/src/quark_vod/application/automation/dependencies.py) 提供默认协作者，子模块可独立调用。门面通过 `_deps()` 汇集本次任务的可替换依赖。任务 CLI 和 ID 继续由 worker 管理。

[待上架发布](../apps/server/src/quark_vod/application/automation/staging.py)先核验元数据、分季目标与缺集证据，再取得播放租约，按季号排序取得作品锁并复查追更尝试，最后写入或修复 STRM、NFO 和图片。仅完整扫描更新作品状态，单季补集只推进对应季的扫描位置，日历追更不改待上架进度。

手动入库和追更都要核对作品目录、NFO 和 TMDB 身份。[通知已接受不代表收录完成](domains/unified-cinema.md#剧集入库后的核对)。[分集剧照补全](domains/automation.md#分集剧照补全)只处理已收录且确实缺图的分集。
