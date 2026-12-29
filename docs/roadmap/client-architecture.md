# 现有能力与目标架构

[跨平台路线图](cross-platform.md) / 设计与验收目标，不代表已交付。

## 1 现有能力和缺口

### 1.1 从一次选片请求看现状

| 环节 | 已有实现 | 对新产品意味着什么 |
| --- | --- | --- |
| 作品与版本 | [Web 详情页](../../apps/admin/src/pages/cinema/CinemaPage.tsx)预设标准、SDR、国语、HDR、REMUX；[Work](../../apps/server/src/quark_vod/domain/identity.py) 把 `variant` 纳入作品键 | 这五个值是兼容旧入口和记录的标识，不是视频全部规格。不能直接把任意规格拼回旧键 |
| 搜索与预检 | [影院资源服务](../../apps/server/src/quark_vod/application/cinema/sources.py) 的 `source_search` 返回分享候选；`inspect_batch` 检查分享；`list_source_files` 返回匹配文件 | 分享不是文件。当前可按文件选择，但接口只取前 100 个匹配项，客户端要能区分“只有一个”和“只看见一个” |
| 具体文件 | 同一模块给文件签发短期候选句柄，内部保存 `selected_fid` 与预览签名；[选片快照](../../apps/server/src/quark_vod/engine/matching/selection_snapshot.py) 再签发一次性内部引用 | 复用“预览 → 精确选择 → 重验”的语义，不让客户端提交任意网盘文件 ID。内部快照不是跨设备播放凭证 |
| 识别与排序 | [画质解析](../../apps/server/src/quark_vod/engine/quality/quality.py) 从名称、尺寸与目录提取部分信息；[身份判定](../../apps/server/src/quark_vod/engine/matching/source_identity.py) 和 [转存服务](../../apps/server/src/quark_vod/engine/transfer/transfer.py) 决定合格集并排序 | 当前 HDR 过滤要求至少 2160p，SDR 规则可能接受未标注文件；目录清晰度提示不等于识别了目录内的 HDR。自动路径会取首项 |
| 已保存与换源 | [影院任务](../../apps/server/src/quark_vod/application/cinema/jobs.py) 区分复用、入库、换源；[换源流程](../../apps/server/src/quark_vod/engine/transfer/replacement.py) 单独处理提交和清理 | 选了另一文件，不等于有权覆盖已保存文件。不能返回旧视频却让界面声称切换成功 |
| 网盘与播放 | [夸克驱动](../../apps/server/src/quark_vod/engine/drives/providers/quark_drive.py) 仍调用 OpenList 创建目录、获取直链、刷新及删除；[官方接口](../../apps/server/src/quark_vod/engine/drives/providers/quark_official.py) 已有授权、保存和任务查询相关实现 | 官方保存可用不等于授权、完整枚举、建目录、读取与续期能完全独立工作。要逐项实测 |
| 服务与权限 | [应用入口](../../apps/server/src/quark_vod/main.py) 装配路由；[影院 API](../../apps/server/src/quark_vod/api/admin/cinema_api.py) 挂在 `/api/admin/cinema`；[媒体 API](../../apps/server/src/quark_vod/api/media/media_api.py) 包含 `/play`、`/pending`、`/media` 等 | 可以复用业务服务，不能把管理员凭据分发给手机或电视，也不能只保护选片而让媒体读取绕过设备权限 |
| 状态与定时任务 | [状态结构](../../apps/server/src/quark_vod/infrastructure/database/state_schema.py)、[数据库](../../apps/server/src/quark_vod/infrastructure/database/db.py)、[转存账本](../../apps/server/src/quark_vod/infrastructure/database/transfer_ledger.py)、[自动化执行器](../../apps/server/src/quark_vod/workers/scheduler/automation_runner.py) 已有持久化、任务队列和独立 worker | 继续让现有服务托管历史数据与调度。客户端不复制服务端数据库，不把 Linux 进程锁和子进程模型移植到手机 |

基线资料：[系统架构](../architecture.md) · [影院集成](../domains/unified-cinema.md) · [资源身份](../domains/source-identity.md) · [多网盘边界](../domains/multi-drive.md) · [转存恢复](../domains/transfer-recovery.md) · [同季偏好](../domains/season-consistency.md)。

### 1.2 首版范围

- **当前：公共架构。** 客户端先用只读端口和模拟引擎固定契约、精确选片和任务恢复；这些测试不等于本地网盘能力已经实现。测试只用临时库，不转存、不构建 APK。
- **第一条真实产品路径：电视独立运行。** 首发不要求部署 Python 服务端；先在目标电视完成 TV0，再按第 5 节验证外部授权、读取、保存、搜索和分发条件。网盘与元数据服务仍可能需要网络，但电视端必须由本地引擎承接已声明支持的流程。
- **可选远程路径：复用 Python 服务。** 受限配对、已存片库和服务端任务可作为另一种运行模式，不能取代独立版目标，也不能把远程适配器测试写成电视端已完成。
- **首个产品：自己的雷鸟电视客户端。** 独立界面内完成搜索、选集、选择具体文件、播放和续播，不跳转到其他播放器。遥控器、Media3、本地凭据存储和安装包是首发实现的一部分；Rust 迁移按模块验收，不能把预留 crate 当成现成引擎。
- **长期方向**：独立运行和自托管共用规则。其他设备、同步、多网盘按实际需要再排，不同时维护多个客户端框架。

## 2 目标架构与代码归属

**建议采用一个业务接口、两种可替换的执行方式，平台功能从外部接入。** 先定接口和依赖方向，不要求现在实现两个执行端。下图虚线是后续接入点。

```text
未来的雷鸟电视 / 其他客户端
          │  传入用户的明确选择，不传网盘文件 ID
          ▼
客户端用例（平台无关） ────→ 意图存储接口：记录操作号，重启后查回
          │         └─────→ 播放器接口：只接收已核验会话与起播位置
          ▼
VodEngine v1：作用域和能力握手，按实际能力提供端口
          ├──── 本地适配器 → Rust 可嵌入核心 → Android 网盘/存储/网络宿主
          ├──── LibraryEngine → 远程只读适配器 → 设备 API → Python / SQLite（可选）
          └──── PlaybackEngine → 合成测试替身：选片 → 受理 → 查回 → 会话
```

| 需要确认的边界 | 建议 | 为什么 |
| --- | --- | --- |
| 什么只写一次 | 作品身份、格式识别、文件筛选、保存与恢复规则归执行引擎 | 现在由 Python 实现。独立版需要同一能力时，才把对应模块移入共享核心，服务端也切到它 |
| 客户端共用什么 | 只读预览、明确确认、操作号关联、状态展示与会话交接 | 不管将来用 React Native、原生界面还是其他客户端，同一操作都遵循相同约定；不要求跨语言共用视图 |
| 什么依设备而变 | 持久化介质、网络和凭据存储、播放器、按键与页面 | 用接口隔开，不让平台 SDK 进入公共流程；服务端仍独立验证设备权限、文件身份和每次媒体读取 |
| 先做哪种模式 | 独立电视主线先行；远程 Python 作为可选模式 | 目标是不依赖 Python 服务端。先用接口和样例隔离平台，再按模块把已验证规则迁入本地核心；远程模式不能冒充独立能力 |

**调用方向**：平台入口负责组装依赖，界面调用用例；用例只看接口，不导入 FastAPI、HTTP 客户端、React Native、Android 或数据库。远程适配器调用现有服务内的受限设备 API，不新增一层部署服务；未来的本地适配器不要求启动 Python。媒体数据由平台播放器直接通过受控数据源读取，不经过界面或业务消息。

**状态归属**：客户端记录“我请求了什么”，执行端负责“是否受理、能否再次提交、最终保存了什么”。设备日志丢失、超时或界面被关掉都不能证明网盘没有执行。引擎提供有范围的会话；播放器是否真正解码出首帧另行报告。

| 层 | 长期负责 | 不应负责 |
| --- | --- | --- |
| Rust Core（独立版启动后） | 逐项接管规格和证据、作品匹配、排序、搜索合并、选片、转存状态转换、网盘协议与跨端共用的追更判定 | 窗口、遥控器、服务端路由、系统后台调度、直接依赖某种媒体库目录 |
| Python Server | API 与权限、设备配对、原队列和进程锁、历史数据适配、工作台、STRM/NFO、Jellyfin、部署与运维 | 再写一套已经由核心接管的识别、排序、网盘请求或保存规则 |
| 电视客户端 | 遥控器交互、选集、选版本、任务状态、设备能力、原生播放器与本机进度 | 从文件名再猜一次 HDR、按大小擅自换片、根据超时自行重发保存 |
| 宿主适配器 | 私密存储、数据库事务、网络、时钟、取消、原生播放器数据源、通知与后台唤醒 | 决定身份是否可放行、写入失败是否允许重试 |
| 现有 Web | 延续管理与点播；逐步消费结构化版本信息、设备管理和任务状态 | 充当安装 App 的必要步骤，或直接连接客户端本地库 |

### 2.1 仓库布局与依赖

下面是仓库的实际布局。目录现在就按最终归属划分，业务能力分阶段实现。电视、移动和桌面目录彼此独立，不把电视的 UI 或原生工具链引入 SDK。

```text
quark-vod/
├── apps/
│   ├── server/                  Python 分发根：pyproject.toml、src/、tests/
│   │   └── src/quark_vod/
│   │       ├── main.py、cli.py  服务和命令行入口
│   │       ├── api/             admin、client、media、middleware
│   │       ├── application/     cinema、library、playback、automation
│   │       ├── domain/          作品键、转存状态、目标回读证据、分享及播放结果
│   │       ├── engine/          search、matching、quality、drives、transfer
│   │       ├── infrastructure/  database、config、drives、storage、http、security、cache、logging
│   │       ├── integrations/    hometheater、jellyfin、openlist、tmdb、strm
│   │       ├── workers/         scheduler、cleanup、maintenance
│   │       └── static/          随包分发的管理台构建结果
│   ├── admin/                   Preact 管理端源码和测试
│   ├── tv/                      首发电视端（预留）
│   ├── mobile/                  移动端（预留）
│   └── desktop/                 桌面端（预留）
├── packages/
│   ├── sdk/                     src/{engine,adapters,usecases,state,ports}、tests/
│   ├── player/                  播放器接口及 Android 适配位置
│   └── ui/                      共享视觉规范
├── core/
│   ├── crates/                  vod-{models,engine,search,quality,matcher,drive,transfer,playback,storage}
│   └── bindings/                python、android
├── contracts/                   v1、schemas/v1、fixtures/v1
├── deploy/                      docker、compose、scripts
├── tests/                       integration、contracts、e2e、fixtures
├── tools/、docs/                开发工具与文档
└── package.json、Makefile       npm 工作区和统一命令
```

| 入口 | 用途 | 禁止的反向依赖 |
| --- | --- | --- |
| [contracts/v1/engine.ts](../../contracts/v1/engine.ts) | 客户端可见的引擎接口与选片、任务、会话结构 | 不引入页面、网络库、Python 或平台 SDK |
| [A/B 样例](../../contracts/fixtures/v1/selection.json)、[意图 Schema](../../contracts/schemas/v1/playback-intent.schema.json) | 各语言共用的合成输入、期望结果和消息结构 | 不存真实账号、鉴权数据、直链或个人片库 |
| [Rust 工作区](../../core/Cargo.toml)、[模块职责](../../core/README.md) | 九个模块已注册，目前只验证点播意图模型，其余业务未迁移 | 不将 Rust 作为现有 Python 服务的运行前提 |
| [SDK 入口](../../packages/sdk/src/index.ts)、[片库用例](../../packages/sdk/src/usecases/library.ts)、[点播用例](../../packages/sdk/src/usecases/playback.ts) | 只读翻页、预览、确认、查回和申请会话；只接收注入的引擎与日志 | 不匹配网盘资源、不直接发 HTTP、不依赖 TV |
| [宿主接口](../../packages/sdk/src/ports/)、[SQLite 日志](../../packages/sdk/src/state/sqlite-journal.ts) | 设备注入数据库和网络，按作用域与操作号持久去重 | 不把设备日志当作服务端操作账本，不存播放地址 |
| [播放器接口](../../packages/player/src/index.ts)、[界面基础样式](../../packages/ui/src/index.ts) | 定义播放会话入口和共享语义色 | 尚未接入 Media3 或实现 TV 页面 |
| [远程只读适配器](../../packages/sdk/src/adapters/remote/library.ts)、[设备 API](../../apps/server/src/quark_vod/api/client/client_api.py) | 校验协议、只读凭据和响应，读取已完成且未被替换的记录 | 不依赖管理会话，不调用自动搜源、转存或媒体代理 |
| [电视](../../apps/tv/)、[移动](../../apps/mobile/)、[桌面](../../apps/desktop/) | 应用入口与平台集成位置，电视优先 | 不复制核心规则，不相互依赖 |
| [SDK 回归](../../packages/sdk/tests/)、[服务端及跨语言回归](../../tests/contracts/test_client_api.py) | 共用样例和临时 SQLite，验证真实响应能被 SDK 消费 | 不接真实写入端，不把模拟结果当实播 |
| [apps/server/](../../apps/server/) 与 [apps/admin/](../../apps/admin/) | 原 Python 服务与 Preact 管理台保持可独立使用 | 不要求它们加载客户端 SDK |

**后续再加**：远程端继续在原服务进程内扩展。独立版启动时再验证共享核心的一个小模块和平台绑定。多一种平台不等于复制一套选片逻辑。契约、应用包、核心和数据库独立版本化。

### 2.2 架构确认之后的电视技术候选

以下是首个消费端的选型建议，不是公共架构的前置条件，也不是本轮已安装的技术栈。

- **界面只选一个框架**。维护者熟悉 React、Vue，首选 [React Native TV](https://github.com/react-native-tvos/react-native-tvos) 的 TypeScript 组件、方向键导航和焦点引导。它是社区分支，锁定已验证的框架、构建工具与播放组件版本；首版不引入另一个 UI 运行时。现有 Preact 只复用与浏览器无关的类型和纯函数，不搬管理台 DOM、Cookie 会话或 CSS。
- **为什么不是 Flutter 或纯 Kotlin**：Flutter 跨桌面和移动的优势暂时用不到；纯 Kotlin + Compose for TV 少一层运行时，但要重学 UI 栈。当前优先降低日常改页面的成本。若真机无法运行目标 RN 版本，或焦点、内存问题经定位确属框架限制，再决定是否**改用**原生 Android，而不是维护两版。安装政策不允许 APK 时，换框架也无济于事。
- **播放器只接 Media3 ExoPlayer**。优先使用能满足电视按键、受限请求和轨道选择的现成原生组件，缺口才写薄 Kotlin 适配。全屏优先验证 [SurfaceView](https://developer.android.com/media/media3/ui/surface?hl=zh-cn)，JS 只发播放命令、接收低频状态；媒体字节不经过 JS。切换 UI 框架不会让硬件突然支持另一种 HDR 或音频格式。
- **迁移的触发条件**：遥控器交互、画质选择和断点续播不要求重写 Python。只有独立运行需要在设备内执行同一规则时，才验证 Android 原生绑定和 Python wheel；其他平台有实用需求后再选技术。
