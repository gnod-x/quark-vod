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
    Ledger --> State[SQLite schema 4]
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
| 谁持有客户端、缓存和媒体流？ | [应用生命周期与播放模式](architecture/playback.md) |
| 设置、维护和容器如何协作？ | [运行与部署](architecture/runtime.md) |
| 工作台和 API 如何分工？ | [Web 边界](architecture/web.md) · [页面行为](web/page-behavior.md) |

[设计取舍](development/decisions.md)解释模块边界的原因。[跨平台目标](roadmap/client-architecture.md)描述未来的客户端，不是上图的部署前提。

## 一次点播如何执行

1. 搜索产生候选。查包、审计和保存共用[作品与分集核验](domains/source-identity.md)，排序分数不替代身份判断。
2. 新请求按分享选驱动，已存任务按持久网盘类型和归属恢复。发起保存前记录意图；结果未知时核对原目标，不能直接再提交一次。
3. 目标回读通过后，[账本](architecture/storage.md#转存账本)在同一事务中保存结果和到期计划。记录已保存不等于播放就绪。
4. [播放协调器](architecture/playback.md)复核对象和可读性。独立模式不改写 STRM；Jellyfin 模式还要核对映射与收录。

## 追更与媒体库

[独立 worker](domains/automation.md)消费共享队列，复用选片与点播能力。追更保存的扫描位置只用于继续查找，不授权写入；同日中断按[已确认的阶段](domains/automation.md#同日续跑)恢复。

手动入库和追更都要核对作品目录、NFO 和 TMDB 身份。[通知已接受不代表收录完成](domains/unified-cinema.md#剧集入库后的核对)。[分集剧照补全](domains/automation.md#分集剧照补全)只处理已收录且确实缺图的分集。
