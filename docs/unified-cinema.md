# 统一影院与 WebUI V4 架构

当前本机版本 **4.0.0**，SQLite schema **4**。Quark-VOD 统一拥有点播协调、影院管理、受控维护、共享任务执行与同源前端资源；Jellyfin2、OpenList、FFmpeg、TMDB、Quark 和搜索服务仍为独立组件。Hub 负责家庭服务入口。WebUI V4 完成固定侧栏、浅深设计系统、影院主从双栏/四步进度、KPI 与全站交互重构，保持原队列、认证和数据保护协议。

## 源码与运行边界

| 源码 | 职责 |
| --- | --- |
| `web/src/`、`web/vite.config.ts` | Vite 8 + Preact + TypeScript strict；5 组 11 页与共享状态/组件 |
| `web/scripts/build.mjs` | 相对依赖拓扑重写、最终字节 SHA-256、确定性 manifest 与只读 check |
| `app/quark_vod/static/admin*`、`admin_assets.py` | 已打包同源资源、白名单/hash/MIME/文件身份校验与安全响应头 |
| `app/main.py` | 启动入口、生命周期、统一认证、异常处理和路由装配 |
| `media_api.py`、`settings_api.py` | 媒体访问、预热、初始化与运行设置 |
| `operations_api.py`、`transfer_admin_api.py` | 能力、追更、管理页面、转存恢复与生命周期 |
| `cinema_api.py` | 固定请求白名单，按需加载影院业务模块 |
| `season_queue.py`、`source_selection.py` | 追更调度、分集上下文和候选核验 |
| `server.py`、`playback_jobs.py`、`playback_ready.py`、`playback_candidates.py` | 点播协调、在途任务、就绪缓存和预览排序 |
| `storage_status.py`、`transfer_audit.py` | 归属与未决意图的本地核对，转存诊断的限定字段读取 |
| `cleanup.py`、`metadata_cleanup.py` | 云端生命周期清理和 Jellyfin 元数据引用清理各自独立，分别执行对象身份与完整引用检查 |
| `season_preferences.py` | schema 外的同季分享、画质与目录轨道偏好，私密原子 JSON |
| `workbench_api/library/operations` | 服务端作品 key、冻结只读预检、固定操作计划与本地操作 |
| `workbench_media/metadata/calendar/people_images/legacy` | 原有引擎适配器，各自独立开关和安全核验 |
| `workbench_settings/memory*_api` | revisioned 非秘密偏好、只影响未来识别的记忆覆盖 |
| `automation_*.py`、`workbench_child.py` | 原共享队列、独立 worker/子进程、有界历史/事件和合作取消 |
| `integrations/hometheater` | 可选影院 job 的包内源码唯一实现 |
| `integrations/jellyfin/scripts` | 项目 wrappers；上游 FFmpeg/ffprobe 独立安装 |

`main.py` 注册媒体、设置、运维、转存、影院、自动化及工作台路由。`cinema_api.py` 只按白名单加载影院业务模块。前后端同仓、分别构建。Node 仅在开发/CI 使用；生产没有 Node 服务。一个 HTTP 进程与可选独立 worker 共享安装版本、数据目录和配置；API 启动不隐式运行任务。worker 最多两个执行槽，工作台复用其队列，不建立第二个调度器或旧宿主代码镜像。

## 影院业务模块

`integrations/hometheater/cinema/` 是影院业务的唯一实现。`catalog` 提供片目和订阅，`sources` 执行候选检查，`confirmation` 处理精确身份确认。`state` 管理有界句柄和驱动代次。`library` 更新 STRM/NFO 并通知媒体库，`jobs` 接单并核对结果，`receipts` 保存有限期的私密收据。宿主经 `gateway` 调用点播服务，`wishlist` 解析心愿单。普通入库按作品和版本加入在途任务，排除换源及终态收据。重启恢复仍需核实当前文件与入口。

### 剧集入库后的核对

手动入库和自动追更共用 `library.notify_library`。入库后先核实本地目录和元数据，再按规范片名检索 Jellyfin。候选按精确映射路径及 TMDB 编号筛选。结果截断、重复或身份冲突时停止。新剧和已有剧都只通知目标作品目录，索引由 Jellyfin 异步完成。

核对新集时须确认实际文件对应非虚拟分集，且父剧、季号、集号一致。追更会保留通知失败的待刷新标记。已写入的 STRM、已接受的通知和已完成的索引可以处于不同阶段，详见[调度规则](automation.md)。

### 综艺与分季

`cinema/catalog.py` 在作品检索时验证季号，在分集详情中合并已转存且能核实的本地节目。`variety.py` 负责节目分类、同季分享的只读检查与追更发现去重。`ProgrammeList.tsx` 在影院内显示节目分段，实际点播仍提交原始季集号。详见[综艺选期与追更](variety.md)。

## 作品与维护流程

能力发现和作品读取不启动 AI 或云写。服务端作品 key 固定分类、规范片名/年份与版本；只有映射 STRM 及其 sidecar 可进入操作，拒绝任意浏览器路径、媒体 URL 和命令。全库范围精确使用 `{"kind":"global"}`。

工作台作品查询由只读 SQLite 分组与有界读取承担，映射超过两万条不会关闭整套范围操作。精确 key、路径与单操作限额见[作品维护契约](workbench-operations.md)；全库操作到达预算时明确提示，不以截断清单授权修改。

日历回填每次最多核验 500 季、插入 1–20 季。预览达到核验或新增预算时返回下一起始位置，
可在同一操作的 `start_index` 参数中继续；默认 0，按作品 key/季号稳定排序。
这不是冻结全库快照，期间片库变化时应重新从 0 核验；已存在的日历不会被覆盖。
Ended/Canceled 回填记录仍等待追更核对当前季补齐，不能仅凭元数据直接退休。

用户选择范围/参数后请求只读预检，服务端将计划私密冻结 15 分钟。页面展示剩余时间、NFO 字段差异、字幕清理行等结构化信息；任一作品、季集、scope 或参数变化立即失效。显式勾选后提交 `preview_id`、设置 revision 和 idempotency key；worker 再检查身份、文件、权限、配置、library/work 锁、Jellyfin 保护和未决写 intent。

远端结果未知时保存收据并阻止盲目重试，只读 reconcile 不重发云写。NFO/字幕使用保持 owner/mode/ACL/xattr 的原子替换；Metadata/People 本地清理使用冻结精确候选与 descriptor-relative unlink，Person API 清理是独立操作。追更日历回填只插入缺行，不改变显式订阅、置顶或预热。见[维护操作](workbench-operations.md)和[阶段协议](workbench-manual-stages.md)。

## 点播与任务恢复

片库推荐/搜索和作品详情是两种明确状态。详情统一持有作品、季集、版本和任务上下文；查源 token 由服务端签发，包内文件必须仍匹配当前范围。海报缺失或失败使用确定性深色文字封面。换源先说明作品、季集、版本、候选与原因，再调用原保护流程，未知结果不被当成成功。

综艺使用独立的 `综艺` 分类：TMDB TV 的 Reality（10764）与 Talk（10767）作品统一归入该目录，动画继续优先归动画类，电影不因同名或相近类型改归综艺。日常发现以两类 genre 的并集查询，排除动画与纪录片；普通地区剧集发现排除这两类 genre。新分类沿用 TV 的季集、追更、占位、保护和有界发现预算，不创建调度器或改变任务开关。已有作品按精确 TMDB ID 复用原地区剧集/历史综艺目录，存储分类与 STRM URL 保持原值，多个相同 ID 目录阻断重复入库；不自动移动文件或数据库记录。自动发现同样跳过旧 TV 目录已有 ID，旧元数据不可读时该分类阶段报告未完成。综艺期数与上下期独立于 TMDB episode 的映射见[分享匹配](share-profile.md#综艺期数上下段与日期)。

`/api/admin/cinema/discovery` 的本地海报补齐只复用已经读取的数据：`saved` 从本次既有 NFO 解析树的顶层 `<thumb>` 取未标类型或 `aspect="poster"` 的 TMDB 图片；`watching` 从日历已解码的 `metadata.item` / `metadata.detail` 取 `poster_path`，核对相同 TV ID，或复用同次 `saved` 中相同 TV ID 的海报，不能混用数值相同的电影 ID。已有 URL 经严格校验后统一为 `https://image.tmdb.org/t/p/w500/<图片文件>`，拒绝其它域名、用户凭据、端口、查询、片段与路径跳转。缺失或不合规时仍返回空海报，由前端绘制文字封面。这一步不增加后端网络请求、文件读取或目录扫描，不建立新缓存，也不回写数据库或 NFO；热门发现保留原有 TMDB 请求，浏览器图片仍按 CSP 从 TMDB 懒加载。

从今日、片库、发现或追更打开作品后，浏览器返回会恢复来源栏目、筛选、排序、焦点与列表位置。从搜索弹窗选中作品后，返回一次回到原搜索结果，再返回一次收起弹窗。选季、选集和切版本不会新增历史条目。

离开详情、切作品、季集或版本会暂停并卸载旧 `<video>`，并清理旧片源。未完成任务转入后台，前进到匹配的作品可以恢复原任务，浏览器导航不会重新提交点播。退出或重连会清空会话内的记录，服务端转存记录仍可查询。

认证后的点播和换源在入队前将任务 ID 的摘要、作品身份、版本和状态写入私密 `DATA_DIR/cinema-jobs.json`。不写分享凭证、地址、原始异常、浏览器令牌或整份作品资料。查询窗口为 24 小时，最多保留 128 条，按 60,000 字节上限提前淘汰。服务重启后，可凭原任务 ID 查询已有结果。查询就绪状态时，无论任务仍在内存还是从收据恢复，都会重新核对当前转存记录和播放入口。失效时清除缓存的播放链接。已改变、已过期或中断的任务提示核对转存记录，查询不会重新发起保存。刷新失败可在后续查询中重试，间隔至少 30 秒。

网页试播仅接受同源 `/play`，重写时保留 BASE 反代前缀。正式客户端通过 STRM `/play` 或 `/pending`、精确身份/save-intent 协调、OpenList 和有界媒体路径播放；Jellyfin2 与独立安装 FFmpeg 承担解码、音轨字幕选择和观看状态。网页不是新播放器后端。

逐集请求只复用相同操作和选择，换源原因及整季范围也须一致。不同文件不能借用对方的成功结果。仅重开已有媒体的请求与换源分别处理。同作品、季、版本的新转存串行。已保存且验证过的对象可通过共享播放 lease 读取，不等待另一集转存。换源仍在维护 lease 与精确 Work/variant 锁下完成，只有新源激活和提交成功后才考虑精确旧文件清理。

剧集片目返回 `season_lock` 及每集 `saved/in_library/strm_state/locked_tier`，WebUI 显示已转存、已入库待点播、未入库三态与本季绑定条。`populate-season` 只接受候选 token，为分享中严格匹配的已播集补本地零空间占位；仅播放集发生云端转存。剧集换源弹窗默认勾选 `apply_season`，false 仅换当前集，true 同步其它未转存集的来源/画质轨道与占位。ready 首次到达及占位成功后，以独立请求序列静默刷新片目，校验原作品/季/版本/generation，不清除 job、候选或当前播放器。历史有效审计/转存可回退为季锁，拉黑偏好失效；主库 schema 为 4。完整策略与接口见[同季锁源](season-consistency.md)。

3.5.2 为未知转存提供管理员隔离恢复：先只读冻结原任务、精确目录、源文件和 STRM 身份，明确接受重复风险后才创建独立目录的唯一候选，成功发布后切换入口；旧行、旧 intent 和旧目录保留。已有任务 ID 或目标时接续原任务，未知结果不自动过期或盲目重提。详见[转存恢复](transfer-recovery.md)。

## 认证、路由与配置

影院候选支持独立缓存的完整分享画像：`sources` 仅复用已有证据排序，`inspect-batch` 通过 1–8 个已登记 token 有界检查（最多两路并发、单分享 8 秒、整批 18 秒），`files` 返回当前作品匹配文件及有过滤原因的只读目录树。`raw-search` 签发最长 1200 秒的有界原始候选 token，`raw-files` 只接受该 token 展开分享。新增操作沿用共享管理 Bearer 认证和严格字段校验，不接收任意 URL/路径，不创建转存任务。画像截断与暂时错误不作为完整缺失证据，实际保存仍走原身份、锁和 intent 保护；详见[分享画像](share-profile.md)。

所有管理 API 兼容共享 Bearer 请求。WebUI 登录后使用 HttpOnly、SameSite=Strict 会话 Cookie，30 天无管理操作后过期。管理员令牌只在登录请求期间使用，提交后清除输入和 JS 内存副本。Cookie 认证的有副作用请求校验同源 Origin。退出/重连旋转 session epoch 并 abort，旧响应及旧 401 不影响新会话。页面采用 per-key 请求序列和卸载取消，跨作品范围另有 generation。

点播主视图与三组 11 个管理路由共用路由器。影院栏目兼容 `#today`、`#library`、`#discover` 和 `#following`。管理页保留 `#tasks`、`#storage`、`#settings` 别名，重连后可凭 `#tasks/<run-id>` 深链读取服务端任务，并通过浏览器前进、后退进出详情。任务详情关闭按钮替换当前历史条目，之后后退不会再次打开该详情。离开有未保存表单的页面时通过原生 Dialog 确认，支持取消、Escape 和焦点回退。

集成设置、自动化、通知和识别记忆各自保留 revision。保存冲突时不覆盖本地输入；重读必须明确放弃或人工合并。Sources 的 GET 新增 snapshot fingerprint revision，V2 PUT 提交该 revision，服务端注册表锁内核对并原子保存；旧客户端省略 revision 仍兼容，磁盘仍 `{version,nodes}`。

通知 Bot token 只写、留空保留，成功保存清空新值；429 显示 `Retry-After`，不自动重发。Cookie 更新提交立即清空。模型与其他密钥继续通过显式环境/文件提供。

## 同源资源与外部职责

Vite 产物经拓扑重写后以最终字节 SHA-256 前 12 位命名，当前 10 个静态资源。构建限定 8–12，后端与 Hub 白名单上限 32；HTML 仅使用相对 `admin-assets/`。API 验证 hash、MIME 和 regular-file 身份；HTML no-store，hash 资源 immutable，使用严格同源 CSP 与 `no-referrer`。

反代必须保留前缀和 Bearer header，并仅转发合法 `admin-(?:[a-z0-9]+-)*[0-9a-f]{12}.js|css` 资源；不通过通用文件代理暴露源码或 manifest 路径。实际代理核验独立于前端 fixture。

IPTV/TVBox/EPG 与第三方弹幕仍是独立集成，工作台仅暴露已配置入口。旧传统库 `auto_sync` 在设置、API、入队与 worker 边界均退役，不能作为可选运行路径恢复。

## 部署与证据

升级 API/worker 前停止旧写入方、核实保护与备份；不能并行运行旧版本、重叠 cron 或新调度器。schema 为 4，设置与识别记忆文件不属于 SQLite schema 迁移；不能恢复旧完整数据库覆盖新的用户活动。

所有新写适配器与任务继续显式 opt-in，单次运行不启用计划。One fixture 使用合成文件、数据库和凭据；健康响应、目录可见、单测和 fixture 不证明外部服务、AI、真实云写、用户设备播放或生产已切换。版本与完成状态见[验收记录](web-ui-acceptance.md)。

## 现代影音列表与无框工作台

片库、发现与作品搜索使用海报网格，候选源与包内文件使用分隔列表。TMDB 图片懒加载，无图或加载失败时显示确定性深色文字封面。详情只显示一套选季。精细指针桌面控件至少 36px，触屏与窄屏至少 44px，复选框通过完整标签提供点击区域。


## WebUI 点播交互（2026-11-30 开发重构）

选定作品、季集和版本后，智能择源调用 sources，优先复用已保存项或提交完整核验通过的匹配，再轮询 job。截断或仅有待确认文件时不能自动选中。页面立即显示检索与提交阶段，候选 token 只在内存中传递，add 只提交 token；换源另含原因，剧集携带布尔 `apply_season` 并保留危险确认。它不自动播放、不整季转存，也不在 add 失败后自动遍历其它候选。

详情操作与点播面板相邻，手机按季集/操作、任务/播放、候选的顺序排列。ready 代表服务端有界读取检查通过；preserved 只保留原入口，不能视为本次重新验源。网络状态读取错误保留最后任务状态并提供刷新，不自动判定为转存失败。未知保存结果先到转存记录核验，不自动重试云写。

候选区把“搜索到分享”和“当前集可用”分成两层状态：先复用缓存证据，服务端明确支持时异步预检首批 5 条未检查候选，可继续后 5 条、仅看匹配或显式按画质排序。批次使用独立序列，不占点播/换源/订阅门禁；每个 token 保留徽标与汇总，切范围/离页中止并作废迟到响应，手动检查优先于旧批次。缺失、失效、仅压缩包和无视频禁用相应点播，暂时失败可重试。`#cinemaFiles` 增加全包/本季清晰度、季覆盖与截断说明，默认匹配列表展示相对路径和时长；全文件树按目录只读展开，没有点播动作。网盘直搜的 token 行通过 `#cinemaRawFiles` 展示同一汇总与只读树。公共 `summary` 只返回白名单计数，不含内部匹配文件、share 或重复树。实际点播仍由服务端再次核验精确文件与保护。

同步 operation 门禁避免同一渲染内连击；generation 变化令旧搜源/提交结果失效，旧 finally 不能释放新操作。切范围卸载旧播放器，后台任务继续使用已有内存恢复机制；退出清空会话，服务端队列与保存 intent 语义不变。
