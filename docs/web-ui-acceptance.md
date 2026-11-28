# 3.4.0a1 WebUI V2 架构与隔离验收记录

本记录对应 2026-11-28 在 Instabox **one** 上验证的 **3.4.0a1 开发候选**，SQLite schema 保持 **3**。本轮证据来自当前 V2 源码、最终静态资源、合成浏览器和源码态真实 API / 独立 worker；不沿用旧版本的发行包、容器或本机部署结果。

**本记录不表示本机已部署、生产已切换或公开发行已完成。** 本机安装身份、生产代理、真实云写、外部 AI / 通知、自然计划执行及用户播放设备必须分别取得当前版本证据。既往版本的部署时间、应用文件数量、资源数量和 API 次数不适用于本候选。

## 实现与事实来源

权威源码为 `web/src/`，采用 **Vite 8 + Preact + TypeScript strict**；`main.tsx` 装配应用，Signals 管理内存会话、主题、路由、确认框、反馈与后台任务，业务页通过统一 scope / dirty hooks 访问唯一 HTTP 客户端。全部 **11 个业务页均为声明式 TSX**，没有将旧 DOM 初始化器或 HTML 字符串作为运行页面。

| 导航组 | 路由 | TSX 页面 |
| --- | --- | --- |
| 影视 | `cinema`、`staging` | `CinemaPage`、`StagingPage` |
| 增强维护 | `enhance` | `EnhancePage` |
| 任务中心 | `automation`、`transfers` | `AutomationPage`、`TransfersPage` |
| 空间与保护 | `overview`、`lifecycle` | `OverviewPage`、`LifecyclePage` |
| 设置与诊断 | `configuration`、`sources`、`notifications`、`tools` | `ConfigurationPage`、`SourcesPage`、`NotificationsPage`、`ToolsPage` |

保留五组导航、11 个路由、三个兼容别名与 `#tasks/<run-id>` 深链。正常导航写入浏览器历史；Back / Forward 与同页任务详情按完整 tab / runId 比较。仅当前路由挂载业务页，构建产物按五个业务组聚合并按需加载。

共享组件包括 Shell、原生 Dialog、Toast / InlineNotice、ResponsiveTable、ReportViewer、ObiStrip 和 CalibratedGauge。视觉为浅深两套「独立影院典藏工作台」tokens、腰封与标尺；900px 以下为有遮罩的导航抽屉，720px 以下表单与记录转为单列。

具体约束见[前端开发](../web/README.md)、[设计系统](../DESIGN.md)、[统一影院职责](unified-cinema.md)、[架构](architecture.md)与[贡献验证](../CONTRIBUTING.md)。

## 最终静态资源

`web/scripts/build.mjs` 是唯一生成入口：先由 Vite 产生中间 chunk，再按依赖关系重写引用，以**最终文件字节 SHA-256 前 12 位**命名。静态及反引号动态 import 均须闭合到 manifest，不采用 Vite 的内部 hash 充当后端身份。

当前 [manifest](../app/quark_vod/static/admin-manifest.json) 为 version 1、入口 `admin.html`，包含 **10 个资源：9 JS + 1 CSS**。JS 为入口、运行时、vendor、共享 core 和五个业务组。构建门禁限定 **8–12** 个资源；API / Hub 白名单上限仍为 **32**，未因本轮重构扩大。

HTML 使用相对 `admin-assets/`，兼容 `/services/vod/` 前缀；保留静态版本锚点，不加入内联脚本或样式。`--check` 已对生成内容作只读逐字节核对。Node / npm 只参与开发、构建和测试，生产继续由 Python API 提供同源静态响应。

## 状态与业务保护

- 管理 token 只在页面内存，连接提交立即清空输入，不写 URL、Cookie、浏览器存储或 DOM 属性。退出 / 重连旋转 epoch 并中止旧请求；旧成功、旧错误和迟到 401 不影响新会话。
- 页面统一 request scope 与每 key 请求序列；卸载中止读取，活动任务仅在页面可见时低频轮询。任务详情保留阶段事件、范围、进度和结构化报告，`partial` / `unknown` 不显示为成功。
- 配置、计划、通知、识别记忆各自绑定读取 revision；Sources 使用服务器 snapshot fingerprint 的原子 CAS。409 保留本地输入，重新读取必须显式放弃或人工合并；记忆列表刷新不替换正在编辑记录持有的 revision。
- 作品、季集与版本来自服务端登记身份；维护范围 / 参数变化立即使旧预检失效。执行仍需冻结 `preview_id`、revision、幂等 key 和显式勾选，由服务端与原共享 worker 再次核验，不接受任意路径、URL 或命令。
- 影院分片库与详情；切作品、季集、版本或返回片库清理旧试播，海报失败有文字降级。未完成任务可在当前会话内跨页恢复完整作品 / job，上下文不跨退出恢复；试播仅允许同源 `/play`。
- 通知 token 保持只写，成功保存清空新输入；429 显示 `Retry-After` 且不自动重试。人工单次执行不启用计划，暂停项保持暂停，`auto_sync` 永久退役。
- 原 library / work 锁、WAL-aware 外部库读取、观看 / 收藏保护、持久 intent、文件身份和原子元数据写入保护保持；SQLite schema 不因前端重构迁移。

## 已通过的源码与隔离检查

下列数字按各自测试层级记录，存在覆盖交集，**不得相加为独立业务场景总数**。fixture 使用合成 token、作品、状态、媒体和保护数据库，不接入真实账号、生产数据库或用户媒体。

| 检查 | 已取得的当前 V2 结果 | 证据 |
| --- | --- | --- |
| Python 源码回归 | 52 个有效测试文件；51 份 unittest 报告合计 **677 项**，另有自定义 runner，见下节 | One 发行证据根的 `final-gates.json`、三段 suite 日志 |
| 前端类型 / 单测 / 格式 | TypeScript strict 类型检查、格式检查通过；Vitest **6 个文件 / 37 项**，其中维护组件 **12 项**已包含在 37 项内 | 发行证据根的 `final-frontend.log`、`final-frontend.exit` |
| 确定性构建 | 当前 10 个 hash 资源完成构建；手机标尺修复后再次 build / 只读 `--check` 通过，exit 0 | `final-frontend.log`、`final-gauge-build.log` / `.exit`；[manifest](../app/quark_vod/static/admin-manifest.json) |
| 响应业务矩阵 | 1440 / 1024 / 820 / 768 / 390 / 320 × 浅深系统主题 × 11 路由，共 **132 组**通过；9 类矩阵条件，page errors / 意外接口均为空 | [responsive-matrix.json](../evidence/v2-global/responsive-matrix.json) |
| 壳层专项 | **6 项**：无 JS 首帧、系统 / 内存主题、dirty 与抽屉、遮罩 / 焦点 / 不推挤、原生确认、重载清会话 | [shell-components.json](../evidence/v2-global/shell-components.json) |
| 导航与会话 | **12 项**：dirty Back / Forward / 点击守卫、同页深链、长版本顶栏、抽屉隔离、离页 abort / 停轮询、确认回焦与旧 401 隔离；page errors / 意外接口为空 | [navigation-contract.json](../evidence/v2-global/navigation-contract.json) |
| 影院与设置交互 | 1440 / 390 两组，每组 **19 类检查、67 次合成 API 交互**；含 Sources CAS、只写通知 / 429、冲突保留、影院离页恢复及季集版本；page errors 为空 | [browser-fixtures.json](../evidence/v2-library/browser-fixtures.json) |
| 影院真实业务接线 | 真实包内业务模块的 **5 项检查**通过；外部请求 0、媒体写入 0 | [cinema-wiring.json](../evidence/v2-library/cinema-wiring.json) |
| 维护完整交互 | 六宽度 × 浅深主题共 **12 组**；每组 17 类命名检查，共 **204 次检查、504 次合成 API 调用**；全部 page errors 为空 | [workbench-fixtures.json](../evidence/v2-maintenance/workbench-fixtures.json)、[最终双套汇总](../evidence/v2-maintenance/final-browser-report.json) |
| 冻结预检竞态 | **11 类**通过，全部 `stale_execute_calls=0`、errors 为空 | [verify_workbench_preview_races.log](../evidence/v2-maintenance/verify_workbench_preview_races.log) |
| 会话 / 作品 / 记忆竞态 | **10 类**通过，含旧成功 / 401、断开重连旧深链、记忆搜索乱序与 revision、作品乱序、混合 scope；全部 errors 为空 | [verify_ui_state_races.log](../evidence/v2-maintenance/verify_ui_state_races.log) |
| 结构化维护报告 | 1440px 深色、390px 浅色两组，每组 **7 次预检、1 次合成 run**；errors 为空 | [verify_enhance_reports.log](../evidence/v2-maintenance/verify_enhance_reports.log) |
| 源码真实 API / 独立 worker | **44 次 HTTP、13 类命名检查、1440 / 390 两视口**通过；具体保护与边界见下节 | [live-source-report.json](../evidence/v2-maintenance/live-source-report.json)、[live 日志](../evidence/v2-maintenance/verify_workbench_live.log) |
| 分批产物视觉取证 | **30 张**真实 Chromium viewport 截图及 DOM 几何；page errors、意外接口、外部请求为空；逐图保留截图 SHA-256 与采集时静态来源 | [视觉 manifest](../evidence/v2-visual/manifest.json) |

One 的源码根为 `/data/workspace/quark-webui-v2-20261128`。上述「发行证据根」为 `/data/workspace/quark-webui-v2-release-20261128/evidence`，本次回读环境为 Python **3.12.15**、Node **22.23.3**；这不是三版 Python 或生产环境均已重新验收的声明。

## Python 首次失败与有效汇总

`final-suite-attempt.log` 保留首次失败，`final-suite.log` 是该次尝试的副本，`final-suite.exit` 为 **2**，不能单凭文件名将它写成整轮成功。失败位于 `test_version_consistency.py` 的健康路径字面量断言：旧测试仅接受单 / 双引号，而 Vite 8 生成了合法反引号字面量。

修正该断言以接受当前构建器的合法输出后，受影响文件与后续文件在 `final-suite-continuation.log`、`final-suite-tail.log` 通过；对应 `.exit` 均为 **0**。有效汇总使用首次尝试中已通过的报告，加 continuation / tail 的通过报告，排除首次失败报告及重复副本，得到 **51 份 unittest / 677 项**，而不是声称首次整轮命令 exit 0。

`test_name_parser.py` 是自定义 `check()` runner。首次尝试日志显示 **39 条 `[PASS]`、0 条 `[FAIL]`，最终 `ALL PASS`**；它计入 52 个源码测试文件，但**不计作额外 unittest 报告或 unittest 项数**。其规则分区、集数口径、模型输出硬校验、故障回落及 4K 判定均为离线合成断言。

## 最后两套浏览器测试的时序修正

维护完整交互与状态竞态的最终日志均已读回，退出码 **0**。测试等待由旧持久 DOM / 固定时延假设改为实际就绪条件：lazy 配置 fieldset 使用 locator expectation；断开完成后才记录旧深链读取基线；主题切换等待属性更新；挂起请求按实际数量等待并保留精确计数断言。

这批修正只改变 fixture 的同步时机。配置保存 / 409 保留输入、冻结范围、显式执行确认、迟到响应隔离和旧任务读取不增加等业务断言均保留；最终源码 / static 未因这批等待修正重新构建或改写。对应结果见[最终双套汇总](../evidence/v2-maintenance/final-browser-report.json)。

## 视觉复核与最后的标尺修复

实际 viewport 复核发现手机 quota 标尺的 70% / 85% 标签存在重叠；已在响应式样式中将首标签改为末端锚定并向左偏移 8px。该局部修复重新生成 CSS / HTML / manifest，9 个 JS 资源身份保持；随后 build 与只读 check 均 exit 0，资源总数仍为 10。

修复后已重采 `overview-quota` 的 1440 / 390 × 浅深 **4 张**，其 `gauge_label_overlaps` 全为空。30 张视觉记录并非一次同静态快照采集：每张截图的 `sha256` 核对图像，每张记录的 `static_sha256` 标识当时来源；顶层快照 / `static_unchanged` 只描述对应采集批次，不覆盖其他批次的历史来源。其余截图保留原采集记录，不将旧图误称为修复后重采。

## 真实 API / worker 检查的范围

`tests/verify_workbench_live.py` 使用当前源码版本 **3.4.0a1** 的真实 Quark-VOD API 与独立 worker 进程，`installed_runtime=false`，全部媒体、token 与保护信息均为合成数据，`external_cloud_or_ai=false`。

44 次 HTTP 覆盖 Bearer、排队幂等、排队取消、预检变化后的 409、浏览器提交字幕清理、mode / xattr 保持、NFO 身份校准且保留剧情、ASS 转 SRT、阶段事件、任务重载、记忆仅影响未来识别、设置 revision 和计划保持暂停。两视口无 page error / 横向溢出；CSP 不包含 `unsafe-eval` / `unsafe-inline`，实际插入的 inline script 被 `script-src-elem` 阻断。

这些结果证明脚本构造的源码态 API / worker 与浏览器流程，不等同于当前 wheel / sdist 的安装态联调，也不证明真实云写、AI、通知接收、自然定时触发或用户设备解码。

## 发行、预览与部署状态

本记录只确认上表有当前证据的源码、前端、浏览器与源码 live 门禁。**当前候选的 wheel / sdist 仓库外非 editable 安装、安装态 API / worker、受限容器、实际 Hub 代理和本机应用切换，需要各自最终证据；不得继承旧版本结论。** 发行制品、payload 一致性和校验和也应由对应发行记录给出。

One 上的合成页面或私有预览不代表本机部署。若另行部署，应按[迁移约束](unified-migration.md)核对 API / worker 同版本、配置与数据目录，保留当前业务数据和后续活动；应用回滚不授权用旧数据库覆盖新活动，也不自动恢复 cron、AI 或已暂停任务。

本文不复用旧版本的资源体积比较、容器身份、固定发行目录、应用文件数量、设备播放或部署结果。源码事实、每项证据与实际运行身份分别核查。

## 最终局部视觉回归

额度标尺在320/390宽浅深主题均无二维标签交叠，净间距分别为8.20/18.49px。任务详情桌面腰封四槽同排、手机2×2；复合表格值保持在同一值列；手机服务腰封独占一行，诊断按钮位于其下。最终30张动态与20张总览viewport均来自同一最终资源，来源及PNG字节校验见 evidence/v2-visual/final-resource-audit.json 和两份manifest；320任务/额度补验各含浅深两例。旧长截图的侧栏捕获缺口不作为视觉通过依据。
