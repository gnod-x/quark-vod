# 自研 Spider 能力补齐计划

> 历史计划：下文状态截至 2026-12-04，未标记完成的事项需重新核对。[当前搜索插件](../../domains/plugins.md) · [文档导航](../../README.md)。

> 2026-12-04 Phase C 工作区状态：Phase A 的 `3.6.4` 公开发布与本机升级已完成，Phase B 的历史点播恢复与剧集、电影真 4K 五秒解码抽检已完成。现役仍为 9/9 搜索节点，其中唯一 Spider 是 `panws_labi_mmpanpan`（`www.mmpanpan.site`）；本阶段没有改动生产配置、升版、部署、重启、提交或推送。源码新增一条经低频实测的 `production` DSL 规则 `huajuan_mx@1`，不足 2–3 条阶段目标；P2/P4/P6 仍为部分完成。Phase D 的 `3.6.5` 发布部署须待监督者审阅 diff 与门禁结果。

## 结论和目标

当前版本是“自研 Spider 基础层”，还没有达到 FongMi/CatVod Spider 生态的完整能力范围。现有实现已经能够在受控的同源 HTTP 请求内完成 PanWebShare HTML、CMS type=1 JSON、CMS RSS/XML 的搜索、分页、详情和夸克分享链接提取，并把候选交给 Quark-VOD 的作品、年份、季集、集号、版本和文件核验流程。CMS JSON/XML 和 PanWebShare/PanWebShareHJ 也提供受限首页分类、首页视频和分类分页；播放接口目前只校验并返回夸克分享候选，不解析分享内容或媒体直链。

本计划把“达到 FongMi Spider 水准”定义为：在不执行远程 Jar、JavaScript 或 Python Spider，不访问夸克分享链接、不登录夸克、不转存和不触发夸克云写的前提下，覆盖常见的首页、分类、搜索、详情、播放解析、动作和能力声明接口；对本地目录中可以安全归类的站点提供经过 fixture 与低频真实验证的内置适配器。不能承诺所有 `csp_*` 站点完全等价运行，因为其中一部分依赖专用 APP 协议、加密、验证码、账号会话或远程代码。

## 当前基线

| 能力 | 当前状态 | 说明 |
| --- | --- | --- |
| `init` | 已实现 | 每次搜索绑定节点、截止时间和同源请求边界 |
| `searchContent` | 已实现 | PanWebShare、CMS JSON/XML、受限 HTML DSL，含分页和 partial 诊断 |
| `detailContent` | 已实现 | 详情 ID 严格对齐，错 ID、重复 ID、缺失详情会降级 |
| 夸克候选归一化 | 已实现 | 只提取 URL，不请求 `pan.quark.cn` |
| `homeContent` / `homeVideoContent` | 部分 | CMS JSON/XML 和 PanWebShare/PanWebShareHJ 均有受限同源首页解析；PanWebShare 仅识别审核过的数字分类与详情卡 |
| `categoryContent` | 部分 | CMS JSON/XML 和 PanWebShare/PanWebShareHJ 有受限分类分页；JSON 可用结构化筛选字段，XML/HTML 筛选未支持 |
| `playerContent` / `playContent` | 候选校验 | 只规范化夸克分享候选；不打开分享页、不解析媒体地址或 headers |
| `action` / `localSearch` | 部分 | `action` 明确 unsupported；`localSearch` 只搜索当前实例内存索引，不联网 |
| 受限解析 DSL | 部分 | HTML、JSON、XML runtime 与静态审计已接入；`huajuan_mx@1` 是唯一 `production` 规则，4 条 `fixture_only` 规则与持久配置、管理清单严格隔离 |
| 站点覆盖 | 部分 | `xiaosa.json` 当前 115 项（109 个 type=3、6 个 type=1），其中 PanWebShare 家族为 6 个加 HJ 1 个，没有八零条目；原生示例目录 19 个 HTTPS 审查候选（17 个 `panwebshare`、2 个 HJ），另有 1 个 DSL 示例，全部默认关闭 |
| 搜源编排 | 工作区已改进 | 来源多样性早停、标题来源对应证据及 provider 交错派发；每矩阵默认和硬上限 5 节点，默认整轮 deadline 仍为 7.5 秒 |
| 生产启用 | 部分启用 | 3.6.4 正式 CAS 已启用 9/9 搜索节点，其中 1 个 Spider：`panws_labi_mmpanpan`（`www.mmpanpan.site`）；其余 Spider 候选仍按逐站门槛管理 |

## 分阶段实施

### P0：契约、安全和可观测性基线（已基本完成，持续回归）

目标是让每个 Spider 请求可截止、可诊断、可审计。

- 保持 `SearchNode` 的 provider、adapter、同源 URL、超时和 query 参数白名单。
- 所有请求禁止跟随跳转，限制响应体大小和总 deadline；跨源详情 ID 直接拒绝。
- 统一 `SpiderPage`、候选 schema 和 `partial` 报告；报告只保留状态码、限流、重定向、页数、详情数、候选数和耗时。
- 配置不携带可执行代码，禁止下载或执行远程 Jar、JavaScript、Python。
- 夸克 URL 只作为候选字符串进入既有核验链，验证阶段不访问分享页。
- Spider 公共请求复用原连接和 HTTP 槽，但发送前去掉 Cookie/Authorization，并显式禁用客户端认证；上游 Set-Cookie 不得随下一详情请求发送。
- 原生 PanWebShare 的挑战检查在解析和索引更新前执行；挑战与有效分类、卡片或分享链接混合时仍立即拒绝，不请求后续详情。
- 为 JSON、XML、PanWebShare 增加错误、挑战页、429、重定向、坏 ID 和空结果 fixture。

涉及文件：`apps/server/src/quark_vod/engine/search/search_plugins.py`、`apps/server/src/quark_vod/engine/search/search_spiders.py`、`apps/server/src/quark_vod/engine/search/panshare_matrix.py`、`tests/integration/test_search_spiders.py`、`apps/server/tests/test_fongmi_provider.py`。

验收：专项测试全部通过；`git diff --check`、`py_compile`、既有搜索回归通过；真实验证只允许低频、串行、单关键词和有限页数。

### P1：补齐可选 Spider 生命周期

目标是提供 CatVod/FongMi 常见方法的稳定 Python 协议，同时允许站点只实现自己支持的能力。

在 `search_spiders.py` 中扩展 `Spider` 基类的可选方法：

- `homeContent(filter=False)`：返回站点分类；CMS JSON/XML 和 PanWebShare/PanWebShareHJ 已实现受限同源解析。
- `homeVideoContent()`：返回首页视频列表；CMS JSON/XML 和 PanWebShare/PanWebShareHJ 已实现。
- `categoryContent(tid, page, filter, extend)`：返回分类分页；CMS JSON 有结构化筛选，XML 和 PanWebShare/PanWebShareHJ 仅提供无筛选分类分页。
- `searchContent(keyword, quick, page)`：保留现有搜索契约。
- `detailContent(ids)`：保留严格 ID 对齐。
- `playerContent(flag, id, vip=False)`：只接受规范夸克分享候选，不打开分享页、不接受媒体直链或 headers。
- `playContent(url)`：只规范化已给出的夸克候选，不访问分享页或媒体地址。
- `action(action, value)`：当前明确返回 unsupported；执行表达式和任意 URL 均不允许。
- `localSearch(keyword)`：只在本地缓存/已收集候选上工作，不额外扩大网络请求。

当前各接口采用 `SpiderPage`、`SpiderHome`、`SpiderPlay` 等明确结果类型，尚未收敛为统一 `SpiderResult`；扩展时要保留 unsupported 与空结果的区别。基类默认实现、能力声明、候选 URL 校验和本地搜索测试已完成。搜索入口现在统一校验关键词、quick 标志和 ASCII 页码；PanWebShare/HJ 搜索与 PanWebShare 分类分页受 next 链顺序约束，首页/分类只接受同源审核过的数字路由和规范详情路径，候选 URL 只接受规范分享路径。站点 action、夸克分享解析、媒体播放 headers 和播放器解密保持明确 unsupported，不作为安全代码交付项。

所有详情适配器共用 `_validate_detail_ids` 输入边界：仅接收 list/tuple，最多 30 个；拒绝 bool、空值、过长、重复和非法 ID。CMS/DSL 使用受限标识符格式，PanWebShare/HJ 使用仅含 ASCII 数字的已支持详情路径格式。校验发生在发请求前；空批次不请求，超限明确报错而不静默截断。每个单次详情响应还必须与请求 ID 严格对齐，错误或缺失 ID 不能借用搜索标题补成另一作品。

涉及文件：`apps/server/src/quark_vod/engine/search/search_spiders.py`、`apps/server/src/quark_vod/engine/search/panshare_matrix.py`、`tests/integration/test_search_spiders.py`、`docs/domains/plugins.md`。

验收：未实现能力明确返回 `unsupported`，不能被误报为“空结果”；Spider/FongMi 专项测试和完整 Python 回归通过。

### P2：受限声明式解析和适配器注册

目标是减少重复 Python 代码，同时保持不可执行和可审计。

- 增加审核过的 adapter registry，配置只能引用仓库内的 adapter 名称和版本。
- 实现有限 HTML CSS selector、有限 JSONPath、XML path、字段映射、详情 ID 模板、分页模板和 URL 模板。
- headers 只允许公开白名单字段；POST body 只能使用结构化模板和关键词/页码变量。
- 禁止任意表达式、导入、函数调用、远程脚本、模板执行和动态代码。
- 每个 DSL 适配器必须有合成 fixture、坏输入测试、超时测试和跨源测试。

`apps/server/src/quark_vod/engine/search/spider_registry.py` 在源码加载时审核精确字段、adapter 专属 selector/path、版本、分级、允许 origin 和大小，以包含这些边界的规范 JSON 摘要保存规则；resolve 只返回独立副本。注册表没有外部文件、网络或 API 注入入口。配置只能以白名单 `spider_rule` 名称和精确 `spider_rule_version` 引用审核规则，不能覆盖 selector、origin、请求模板或规则正文。

规则分为 `production` 和 `fixture_only`。原有 `fixture_cards@1`、`fixture_json_cards@1`、`fixture_json_post_cards@1`、`fixture_xml_cards@1` 继续只供合成回归；持久配置和管理 API 均拒绝这些规则，即使节点关闭或使用 `.invalid` 也不能持久化。离线测试可构造受限 `.invalid` 合成快照，管理 API/WebUI 只列出 `production` 的名称、版本和 adapter，不返回规则正文。

Phase C 唯一新增真实规则为 `huajuan_mx@1` / `dsl_html`，固定绑定 `https://www.huanjuanwp.shop`。搜索按 `div.module-card-item` 分组，从标题锚点读取名称与详情路径；旧回退以全页锚点扫描，易受导航数量、空海报标题和更新提示影响，现已改为按结果卡提取真实标题。有限 `id_template` 只从固定同源路径提取 ID，详情通过实际页面标识严格对齐；`vod_play_url` 的 `all=true` 只收集声明 selector 的分享字段，每行最多 30 个节点、总计 16 KiB，超限报错。规则可用 GET 或受限 JSON POST；POST 最多 32 个扁平标量字段、16 KiB，变量仅有 `{keyword,page,id,tid}`，请求头仅为公开白名单，禁止 Cookie、Authorization、表达式或动态执行。

花卷原生适配器以《爱你》单页获得 16 条搜索行、首条详情 1 个规范夸克候选；仅对该已通站补测一次《庆余年》，真实 DSL 获得 3 条搜索行、首条详情 ID 对齐率 1.0、2 个规范候选。该生产分级只表示源码审核、合成 fixture 和公开协议 canary 已通过，不代表生产启用、候选身份或文件可用。其余公开候选未达到新增真实 DSL 的门槛，未为满足数量注册未验证规则；2–3 条真实 DSL 的阶段目标尚未达到。

`tests/integration/test_search_spiders.py` 另以本地 mock 验证 DSL 适配器的过期 deadline、跨源 URL 在网络调用前被拒、结构化 POST body 与本地 HTTP mock 的请求编码；`apps/server/tests/test_spider_dsl.py` 覆盖坏模板、坏 selector、注册项、POST body 和解析边界。该证据只验证安全边界，不替代真实站点规则。

真实规则使用独立脱敏合成 fixture，回归覆盖正常、空结果、坏输入、超时、跨源、详情错 ID、多分享上限和静态审计；HTTP MockTransport 另覆盖客户端预置 Cookie/Auth、上游 Set-Cookie、无重定向、错误响应关闭和原槽释放。benchmark 继续验证候选指纹、30 条 reviewed real 门槛与质量 gate，不能替代真实基准。最终完整离线回归组数、项数及门禁状态见 Phase C 报告，不沿用旧版本统计作为本轮结果。

涉及文件：`apps/server/src/quark_vod/engine/search/spider_dsl.py`、`apps/server/src/quark_vod/engine/search/spider_registry.py`、`apps/server/src/quark_vod/engine/search/spider_rules.py` 及对应测试；受限 DSL runtime 与审核规则清单已接入，P2 的实际站点覆盖仍未完成。

验收：静态审计确认无 `eval`、`exec`、远程代码加载；同一 fixture 在受限和错误输入下结果确定。

### 通用搜索预算与真实低频 canary 的边界

两类预算用途不同，不能互相替代。用户搜索入口的 `fetch_spider` 属于召回路径：它在调用方共享截止时间内运行，最多扫描 3 页，并可为同一批搜索行请求多个详情；高层搜索还可能同时调度多个节点。这些上限用于控制前台延迟和线程容量，通用搜索的空结果或 `partial` 报告不能作为站点接入证据。

真实低频 canary 只读取显式关闭的 HTTPS 候选目录，支持原生适配器及源码内已审核的 `production` DSL 引用；不加载生产配置或远程规则。逐站严格串行，每站最多 1 页搜索，必要时只请求首条安全详情；跨站和搜索到详情的每次请求均间隔至少 3 秒，禁止重试、备用域并发和跟随重定向。低频休眠计入墙钟审计耗时，独立于单站最多 14 秒的网络 deadline；单请求最多 7 秒，不因休眠挤占详情预算，也不获得额外网络预算。遇到 `429`、任何 `3xx`、挑战页、超时或断连立即停止该站。

canary 不访问 `pan.quark.cn`，不登录夸克、不转存、不云写，不携带 Cookie/Authorization，也不把通用搜索的多页/多详情并发上限带入探测。策略字段明确写出 `max_search_pages=1`、`max_details=1`、`follow_redirects=false`、`retries=0` 和 `quark_requests=0`。

每站记录可审阅的安全字段：`site_id`、`host`、`adapter`、查询词、搜索 HTTP 状态/内容类型/响应字节/耗时、搜索行数、是否尝试详情、详情 HTTP 状态/内容类型/响应字节/耗时、详情 ID 对齐结果、规范夸克候选数量、`partial`、重定向/限流标志和停止原因。候选只记录数量或脱敏指纹，不在报告中写入口令、Cookie、令牌或原始分享地址；没有详情请求时明确标记 `detail_attempted=false`，不能把列表无候选解释为全网无源。

canary 只有在搜索和必要详情均完成、详情 ID 100% 对齐、存在规范夸克候选，并通过作品、年份、季集、版本和文件身份核验后才可进入人工 `quark_usable` 候选。出现重定向、挑战/限流、协议解析失败、详情缺失或错配、候选身份核验失败、访问夸克分享或云写，以及使用 fixture 代替真实记录，均拒绝启用并保留 `partial`/`unavailable` 原因；部分完成的候选只能保留待复核，不能写成“无资源”。

### P3：标准 CMS 站点接入

目标是优先覆盖本地可验证的公开协议，而不是盲目导入站点配置。

首批 6 个 type=1 CMS：`sdzyapi.com`、`ikunzyapi.com`、`bfzyapi.com`、`caiji.kuaichezy.org`、`tyyszy.com`、`cj.lziapi.com`。逐站记录协议、可用能力、请求预算、返回状态和失败原因，记录见[Spider 站点接入台账](../../archive/verification/spider-site-catalog.md)。

初始候选模板见 [`spider-cms-catalog.example.json`](../../../examples/spider-cms-catalog.example.json)。六个节点默认关闭；只有逐站低频验证出有效夸克候选并完成身份核验后，才可人工启用。

- 搜索、分页、详情先走 `cms_json`。
- 对能安全提供分类的站点实现 `categoryContent`。
- 只有返回可公开验证播放地址且不需要账号/解密的站点才实现 `playerContent`。
- 每站增加 fixture、节点 fingerprint、低频 canary 和能力矩阵。
- 真实请求按单站串行、每次最多一页搜索和一次详情，遇到 429、挑战页或重定向立即停止该站点。

验收：每个启用站点都有 fixture、成功/partial/限流统计；无法安全实现的站点保持禁用并记录原因。

### P4：PanWebShare 变体和公开 HTTP 专用适配器

目标是覆盖可以明确审查协议的站点。

- 先验证当前快照 6 个 `csp_PanWebShare` 和 1 个 `csp_PanWebShareHJ` 的模板差异；历史独立候选另记来源。
- 再按公开 HTTP 协议审查 XBPQ、Bilibili、公开 HTML 等类型；每个类型使用独立 adapter，不根据 `api` 或 `ext` 自动猜测。
- APP、签名、加密、验证码、登录会话或远程 Jar 依赖的类型不纳入通用 Spider；在能力矩阵中标记 `unsupported`。

验收：每种 adapter 独立 fixture、独立请求预算、独立回归和低频真实记录；任何解析失败都保留已完成候选并标记 partial。

当前进度：原生 `panwebshare_hj` 保留专用 HJ selector，并修复花卷模块卡回退结构；原生覆盖适用的 PanWebShare 不另造 DSL 规则。19 条原生 HTTPS 审查模板中有 17 个 `panwebshare` 和 2 个 HJ，全部默认关闭；另有默认关闭的[花卷 DSL 模板](../../../examples/spider-dsl-catalog.example.json)。当前本地 `xiaosa.json` 为 115 项，PanWebShare 家族 6 个加 HJ 1 个，没有八零条目，历史独立搜集候选与本地目录来源分开记录。

本轮花卷通过上述两组低频协议验证；蜡笔原域、备用域及快映、虎斑、闪电等候选按独立网络预算复检，其余公开站也按相同边界审查。失败、限流、挑战、重定向、动态签名/会话或非夸克协议均按原因淘汰，不为凑数量绕过限制。逐站 HTTP、搜索行数、详情和候选数量见[站点台账](../../archive/verification/spider-site-catalog.md)及 Phase C 报告；历史某次出现候选不替代本轮可用性证据。P4 仍未完成，协议通过的花卷也尚待身份、文件与真实播放验收。

### P5：Quark-VOD 业务集成和 WebUI

目标是让管理员能看懂能力和失败原因。

- 统一候选进入作品、年份、季集、版本和文件核验。
- WebUI 显示 adapter、能力、最近成功率、P95、partial、429 和重定向状态。
- 搜索报告增加“未实现能力”和“资源未找到”的明确区分。
- 保持节点熔断、缓存、请求预算和失败源诊断；不因新增 Spider 绕过现有保护。

管理状态保留逐适配器能力矩阵；WebUI 标出播放仅校验候选、分享/媒体解析未实现和 action 未实现。`result_state` 将完成无候选记为 `not_found`、请求未完成记为 `unavailable`，提前停止时在途及排队节点均明确记为 `skipped`。现有管理接口仅增加审核规则元数据，通过既有 schema 兼容前端；Phase C 未修改 `apps/admin/src/` 或 10 个内容寻址静态资源，历史前端门禁证据不等于本轮重新构建。

Phase C 修复 `pansou_local` 单节点先返回大量未核验候选就触发 sufficient 的编排缺陷。至少 5 个标题得分 ≥85 的候选且含匹配标题 4K 提示仍是基础门槛；启用至少两个符合分类的独立节点且仍有在途或排队节点时，还须有至少两个节点贡献匹配候选。只有一个启用节点，或其余节点均已完成时，允许单源终止。按节点 ID 计数，重复查询、非匹配标题和 `daily_hot` 不增加多样性；合并后的 `source_names` 保留标题与来源对应，不能借用另一节点的高分标题或无关 4K 标签。矩阵内与外层查询聚合都执行门禁，deadline 到期保留已合并候选和未完成诊断，不再误标 sufficient。

每组矩阵默认及硬上限均为 5 节点；按 `pansou`、`spider`、`html`、`tg_web`、`json`、`fongmi` 及扩展 provider 轮询，族内保留配置顺序，首个 Spider 即使在配置末尾也能进入首批。矩阵 2 组、HTTP 24 槽、daemon 任务 64 槽、熔断和缓存边界保持；默认整轮 7.5 秒绝对 deadline 仍包含排队，评分过程也检查截止。内部缓存格式 7 升至 8，避免旧单源早停缓存遮蔽修复。相关公平调度、来源多样性、错配证据和超时保留候选回归见 `apps/server/tests/test_search_scheduling.py`。

验收：WebUI typecheck、test、lint-format、build、check；后端 API、配置 CAS、报告脱敏和旧客户端兼容测试通过。

### P6：真实基准、发布和部署门槛

目标是用数据判断是否接近目标，而不是凭单次成功宣称完成。

- 准备至少 30 个有明确作品名、年份、季集和版本的样本。
- 统计召回率、精确率、P50/P95 延迟、节点成功率、partial 比例和限流比例。
- 基准工具提供严格的夸克分享链接指纹化：只接受规范 HTTPS `pan.quark.cn/s/<分享码>`，可验证单个四位 `#pwd=` 片段但不将口令纳入身份指纹；拒绝 query、端口、额外/编码路径、异常域名协议及不规范片段，只输出 SHA-256 指纹。该能力及质量门禁已由 `test_spider_benchmark.py` 13 项测试覆盖，不代表真实基准已运行。
- 审计确认验证过程没有请求 `pan.quark.cn`、没有登录夸克、没有转存和云写。
- 通过 wheel、sdist、隔离容器、WebUI 和现有 Python 回归。
- 生产部署前保留备份、回滚步骤和明确的配置 diff；当前计划不自动部署、不修改生产搜索配置、不提交或推送。

只有当 P0–P6 的适用项都完成并通过门槛，才能称为“在安全边界内达到 FongMi 常见 Spider 能力范围”。仍不能宣称覆盖所有远程代码型 `csp_*` 站点。

## 任务状态

- [x] P0：搜索/详情/候选安全基线
- [/] P1：安全支持范围内的可选生命周期代码已补齐并硬化（基类、CMS JSON/XML/PanWebShare/PanWebShareHJ 首页/分类、规范候选播放、本地搜索及输入/分页校验）；action、分享解析和播放器解密保持 unsupported，不能因此宣称兼容远程 Spider 完整协议
- [/] P2：受限 HTML/JSON/XML DSL、静态审计与 production/fixture_only 隔离已落地；唯一真实规则 `huajuan_mx@1` 通过合成 fixture 及公开低频 canary，固定花卷 shop origin，4 条 fixture 规则仍禁止持久化和对管理端暴露。2–3 条真实规则目标未达到，实际站点覆盖与业务验收仍未完成
- [/] P3：6 个标准 CMS 关闭状态模板已加入；2026-12-03 one 低频单页探测中，IKUN、暴风、量子搜索和首条详情均走通但没有规范夸克候选，SDZY、快车、天涯返回 HTML；无站点通过可用候选门槛，全部保持关闭
- [/] P4：19 条原生 HTTPS 审查模板（17 个 PanWebShare、2 个 HJ）和 1 条 DSL 模板全部关闭。花卷修复并通过公开单页、首条详情验证；其它候选结果逐站记录，失败或协议不在安全范围者按台账淘汰，不将历史候选数量当本轮成功。新增高可靠站点覆盖、身份、文件和真实播放验收仍未完成
- [x] P5：候选仍进入既有身份/季集/文件核验，管理能力与失败诊断保留；工作区新增来源多样性门禁、标题来源证据、公平 5 槽及凭据隔离，前端资源与生产配置本轮未改。最终配置 CAS、API/兼容、脱敏及离线回归状态见 Phase C 报告
- [/] P6：Phase A 的 `3.6.4` 公开发行与 108 文件一致核验、Phase B 历史任务恢复及剧集/电影真 4K 五秒解码抽检已完成，但不代表本轮新 Spider 规则的身份/文件/播放验收。Phase C 全量离线回归及包/容器门禁分别以本轮报告记录，不借用旧统计；低频 canary 不访问夸克或云写。30 样本人工审核真值、召回/精确率与 P50/P95、其余真实规则覆盖仍未完成。现役唯一 Spider 在早期《庆余年》业务样本中为早停/零候选，有效候选来自 `pansou_local`，不能记成 Spider 产出。Phase D 待审后才升级 `3.6.5`，并安排新节点的独立业务复测

每完成一个阶段，都必须先运行该阶段的测试并更新本文件状态；未通过验证不得勾选，也不得把工作区实现描述为生产已启用。
