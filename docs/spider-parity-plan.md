# 自研 Spider 能力补齐计划

> 2026-12-04 基线同步：3.6.3 已公开发布，本机已升级至 3.6.4。正式 CAS 已启用 1 个 PanWebShare Spider 节点 `panws_labi_mmpanpan`（`www.mmpanpan.site`），9/9 搜索节点启用；《庆余年》真实点播样本的有效候选来自复活后的 `pansou_local`，Spider 在该测试中因早停或零候选，不能计为 Spider 产出。`xiaosa.json` 本地快照当前为 115 项。P2/P4/P6 仍有真实站点 DSL 规则、其余站点覆盖和 30 样本真实基准等未完成项。

## 结论和目标

当前版本是“自研 Spider 基础层”，还没有达到 FongMi/CatVod Spider 生态的完整能力范围。现有实现已经能够在受控的同源 HTTP 请求内完成 PanWebShare HTML、CMS type=1 JSON、CMS RSS/XML 的搜索、分页、详情和夸克分享链接提取，并把候选交给 Quark-VOD 的作品、年份、季集、集号、版本和文件核验流程。CMS JSON/XML 和 PanWebShare/PanWebShareHJ 也提供受限首页分类、首页视频和分类分页；播放接口目前只校验并返回夸克分享候选，不解析分享内容或媒体直链。

本计划把“达到 FongMi Spider 水准”定义为：在不执行远程 Jar、JavaScript 或 Python Spider，不访问夸克分享链接、不登录夸克、不转存和不触发夸克云写的前提下，覆盖常见的首页、分类、搜索、详情、播放解析、动作和能力声明接口；对本地目录中可以安全归类的站点提供经过 fixture 与低频真实验证的内置适配器。不能承诺所有 `csp_*` 站点完全等价运行，因为其中一部分依赖专用 APP 协议、加密、验证码、账号会话或远程代码。

## 当前基线

| 能力 | 当前状态 | 说明 |
| --- | --- | --- |
| `init` | 已实现 | 每次搜索绑定节点、截止时间和同源请求边界 |
| `searchContent` | 已实现 | PanWebShare、CMS JSON、CMS XML，含分页和 partial 诊断 |
| `detailContent` | 已实现 | 详情 ID 严格对齐，错 ID、重复 ID、缺失详情会降级 |
| 夸克候选归一化 | 已实现 | 只提取 URL，不请求 `pan.quark.cn` |
| `homeContent` / `homeVideoContent` | 部分 | CMS JSON/XML 和 PanWebShare/PanWebShareHJ 均有受限同源首页解析；PanWebShare 仅识别审核过的数字分类与详情卡 |
| `categoryContent` | 部分 | CMS JSON/XML 和 PanWebShare/PanWebShareHJ 有受限分类分页；JSON 可用结构化筛选字段，XML/HTML 筛选未支持 |
| `playerContent` / `playContent` | 候选校验 | 只规范化夸克分享候选；不打开分享页、不解析媒体地址或 headers |
| `action` / `localSearch` | 部分 | `action` 明确 unsupported；`localSearch` 只搜索当前实例内存索引，不联网 |
| 受限解析 DSL | 部分 | HTML、JSON、XML 受限 runtime、GET/结构化 JSON POST、静态审核器和 `DslHtmlSpider` 已接入；4 个规则仅用于合成 fixture，尚无真实站点规则 |
| 站点覆盖 | 部分 | 当前本地 `xiaosa.json` 快照共 115 项；PanWebShare 示例目录现含 12 个 `panwebshare` 与 2 个 `panwebshare_hj` 候选，未通过身份/文件验收的候选保持关闭；其余条目多为专用 `csp_*` |
| 生产启用 | 部分启用 | 3.6.4 正式 CAS 已启用 9/9 搜索节点，其中 1 个 Spider：`panws_labi_mmpanpan`（`www.mmpanpan.site`）；其余 Spider 候选仍按逐站门槛管理 |

## 分阶段实施

### P0：契约、安全和可观测性基线（已基本完成，持续回归）

目标是让每个 Spider 请求可截止、可诊断、可审计。

- 保持 `SearchNode` 的 provider、adapter、同源 URL、超时和 query 参数白名单。
- 所有请求禁止跟随跳转，限制响应体大小和总 deadline；跨源详情 ID 直接拒绝。
- 统一 `SpiderPage`、候选 schema 和 `partial` 报告；报告只保留状态码、限流、重定向、页数、详情数、候选数和耗时。
- 配置不携带可执行代码，禁止下载或执行远程 Jar、JavaScript、Python。
- 夸克 URL 只作为候选字符串进入既有核验链，验证阶段不访问分享页。
- 为 JSON、XML、PanWebShare 增加错误、挑战页、429、重定向、坏 ID 和空结果 fixture。

涉及文件：`app/quark_vod/search_plugins.py`、`app/quark_vod/search_spiders.py`、`app/quark_vod/panshare_matrix.py`、`tests/test_search_spiders.py`、`tests/test_fongmi_provider.py`。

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

所有详情适配器共用 `_validate_detail_ids` 输入边界：仅接收 list/tuple，最多 30 个；拒绝 bool、空值、过长、重复和非法 ID。CMS/DSL 使用受限标识符格式，PanWebShare/HJ 使用仅含 ASCII 数字的已支持详情路径格式。校验发生在发请求前；空批次不请求，超限明确报错而不静默截断。本轮 `test_search_spiders.py` 的 41 项专项回归覆盖该契约和零请求断言。

涉及文件：`app/quark_vod/search_spiders.py`、`app/quark_vod/panshare_matrix.py`、`tests/test_search_spiders.py`、`docs/plugins.md`。

验收：未实现能力明确返回 `unsupported`，不能被误报为“空结果”；Spider/FongMi 专项测试和完整 Python 回归通过。

### P2：受限声明式解析和适配器注册

目标是减少重复 Python 代码，同时保持不可执行和可审计。

- 增加审核过的 adapter registry，配置只能引用仓库内的 adapter 名称和版本。
- 实现有限 HTML CSS selector、有限 JSONPath、XML path、字段映射、详情 ID 模板、分页模板和 URL 模板。
- headers 只允许公开白名单字段；POST body 只能使用结构化模板和关键词/页码变量。
- 禁止任意表达式、导入、函数调用、远程脚本、模板执行和动态代码。
- 每个 DSL 适配器必须有合成 fixture、坏输入测试、超时测试和跨源测试。

已实现 `app/quark_vod/spider_registry.py` 的源码内规则审计器：校验精确字段、adapter 专属 selector/path、版本、重复项和大小；规则快照以规范 JSON 摘要保存，resolve 只返回独立副本。规则可使用 GET 或受限 JSON POST；POST 只接受同源静态 URL、最多 32 个扁平标量字段、16 KiB JSON body 与 `{keyword,page,id,tid}` 固定变量，请求头仅接受公开白名单字段，拒绝 Cookie、Authorization 和其他方法。`app/quark_vod/spider_rules.py` 装载 4 个 fixture-only HTML/JSON/XML 规则；规则不能由文件、API 或搜索配置注入，也不会出现在管理 API/WebUI 可选清单。这些规则不代表任何真实站点已启用，真实来源仍需逐站 fixture 与低频验证。DSL 解析原语见 `app/quark_vod/spider_dsl.py` 和 `tests/test_spider_dsl.py`。

`tests/test_search_spiders.py` 另以本地 mock 验证 DSL 适配器的过期 deadline、跨源 URL 在网络调用前被拒、结构化 POST body 与本地 HTTP mock 的请求编码；`tests/test_spider_dsl.py` 覆盖坏模板、坏 selector、注册项、POST body 和解析边界。该证据只验证安全边界，不替代真实站点规则。

本轮 HJ 适配器及后续边界修正后的核心定向回归：`test_search_spiders.py` 41 项、`test_spider_dsl.py` 16 项、`test_fongmi_provider.py` 8 项、`test_spider_benchmark.py` 13 项、`test_search_plugins.py` 21 项（99 项）；新增 `test_spider_canary.py` 16 项后，Spider 相关定向回归共 115 项，one 上全部通过。benchmark 的 13 项覆盖候选指纹、30 条 reviewed real 门槛和可选质量 gate；canary 仅使用本机 `httpx.MockTransport`，不访问夸克分享或执行云写。最新完整 `make test-offline` 为 63 个脚本组、824 项（5 项跳过），退出码为 0。

涉及文件：`app/quark_vod/spider_dsl.py`、`app/quark_vod/spider_registry.py`、`app/quark_vod/spider_rules.py` 及对应测试；受限 DSL runtime 与审核规则清单已接入，P2 的实际站点覆盖仍未完成。

验收：静态审计确认无 `eval`、`exec`、远程代码加载；同一 fixture 在受限和错误输入下结果确定。

### 通用搜索预算与真实低频 canary 的边界

两类预算用途不同，不能互相替代。用户搜索入口的 `fetch_spider` 属于召回路径：它在调用方共享截止时间内运行，最多扫描 3 页，并可为同一批搜索行请求多个详情；高层搜索还可能同时调度多个节点。这些上限用于控制前台延迟和线程容量，通用搜索的空结果或 `partial` 报告不能作为站点接入证据。

真实低频 canary 只用于逐站审计，必须按站点串行执行：每站最多 1 页搜索和 1 条必要详情，禁止重试、备用域并发和跟随重定向；遇到 `429`、任何 `3xx`、挑战页、超时或连接中断立即停止该站点。canary 不访问 `pan.quark.cn`，不登录夸克、不转存、不触发云写，也不把通用搜索的多页/多详情并发上限带入探测。当前记录的策略字段应明确写出 `max_search_pages=1`、`max_details=1`、`follow_redirects=false`、`retries=0` 和 `quark_requests=0`。

每站记录可审阅的安全字段：`site_id`、`host`、`adapter`、查询词、搜索 HTTP 状态/内容类型/响应字节/耗时、搜索行数、是否尝试详情、详情 HTTP 状态/内容类型/响应字节/耗时、详情 ID 对齐结果、规范夸克候选数量、`partial`、重定向/限流标志和停止原因。候选只记录数量或脱敏指纹，不在报告中写入口令、Cookie、令牌或原始分享地址；没有详情请求时明确标记 `detail_attempted=false`，不能把列表无候选解释为全网无源。

canary 只有在搜索和必要详情均完成、详情 ID 100% 对齐、存在规范夸克候选，并通过作品、年份、季集、版本和文件身份核验后才可进入人工 `quark_usable` 候选。出现重定向、挑战/限流、协议解析失败、详情缺失或错配、候选身份核验失败、访问夸克分享或云写，以及使用 fixture 代替真实记录，均拒绝启用并保留 `partial`/`unavailable` 原因；部分完成的候选只能保留待复核，不能写成“无资源”。

### P3：标准 CMS 站点接入

目标是优先覆盖本地可验证的公开协议，而不是盲目导入站点配置。

首批 6 个 type=1 CMS：`sdzyapi.com`、`ikunzyapi.com`、`bfzyapi.com`、`caiji.kuaichezy.org`、`tyyszy.com`、`cj.lziapi.com`。逐站记录协议、可用能力、请求预算、返回状态和失败原因，记录见[Spider 站点接入台账](spider-site-catalog.md)。

初始候选模板见 [`spider-cms-catalog.example.json`](../examples/spider-cms-catalog.example.json)。六个节点默认关闭；只有逐站低频验证出有效夸克候选并完成身份核验后，才可人工启用。

- 搜索、分页、详情先走 `cms_json`。
- 对能安全提供分类的站点实现 `categoryContent`。
- 只有返回可公开验证播放地址且不需要账号/解密的站点才实现 `playerContent`。
- 每站增加 fixture、节点 fingerprint、低频 canary 和能力矩阵。
- 真实请求按单站串行、每次最多一页搜索和一次详情，遇到 429、挑战页或重定向立即停止该站点。

验收：每个启用站点都有 fixture、成功/partial/限流统计；无法安全实现的站点保持禁用并记录原因。

### P4：PanWebShare 变体和公开 HTTP 专用适配器

目标是覆盖可以明确审查协议的站点。

- 先验证 7 个 `csp_PanWebShare` 和 1 个 `csp_PanWebShareHJ` 的模板差异。
- 再按公开 HTTP 协议审查 XBPQ、Bilibili、公开 HTML 等类型；每个类型使用独立 adapter，不根据 `api` 或 `ext` 自动猜测。
- APP、签名、加密、验证码、登录会话或远程 Jar 依赖的类型不纳入通用 Spider；在能力矩阵中标记 `unsupported`。

验收：每种 adapter 独立 fixture、独立请求预算、独立回归和低频真实记录；任何解析失败都保留已完成候选并标记 partial。

当前进度：`panwebshare_hj` 使用专用 `a.hj-title` 搜索卡和 `div.hj-download-row` 详情行 selector；合成回归覆盖忽略普通卡片/下载行以及同一详情行先出现非夸克链接、后出现夸克候选。花卷原域单页请求被连接重置中断后已停止且未重试；花卷备用 shop 域完成一页搜索和首条详情解析，出现 1 个规范夸克候选。该证据尚未覆盖作品身份、文件核验或真实播放，P4 不因此视为完成，两个 HJ 候选均保持关闭。

### P5：Quark-VOD 业务集成和 WebUI

目标是让管理员能看懂能力和失败原因。

- 统一候选进入作品、年份、季集、版本和文件核验。
- WebUI 显示 adapter、能力、最近成功率、P95、partial、429 和重定向状态。
- 搜索报告增加“未实现能力”和“资源未找到”的明确区分。
- 保持节点熔断、缓存、请求预算和失败源诊断；不因新增 Spider 绕过现有保护。

当前管理状态已新增逐适配器能力矩阵；WebUI 标出播放仅校验候选、分享/媒体解析未实现和 action 未实现。`result_state` 将完成无候选记为 `not_found`、请求未完成记为 `unavailable`，提前停止时明确记录尚未启动的节点为 `skipped`。配置 CAS、API 鉴权/兼容、报告脱敏、Spider 状态及旧客户端回归通过。另在云主机 one 的 Node 22.23.3、npm 10.9.9 环境重新运行 `npm ci` 及 `typecheck`、`test`、`lint-format`、`build`、`check`，五项全部通过；`check` 确认生成的 `admin.html` 与 10 个内容寻址静态资源一致。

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
- [/] P2：受限 HTML/JSON/XML DSL、源码内静态规则审计器和 `DslHtmlSpider` 已接入；GET 与受限结构化 JSON POST 通过合成 fixture，4 个规则均标记为 fixture-only 且不暴露为可选规则，真实站点规则仍未完成
- [/] P3：6 个标准 CMS 关闭状态模板已加入；2026-12-03 one 低频单页探测中，IKUN、暴风、量子搜索和首条详情均走通但没有规范夸克候选，SDZY、快车、天涯返回 HTML；无站点通过可用候选门槛，全部保持关闭
- [/] P4：PanWebShare/PanWebShareHJ 本轮按每站一页搜索、必要时一条详情、无重试、禁重定向执行；示例目录含 12 个 `panwebshare` 与 2 个 `panwebshare_hj` 候选，均默认关闭。新增备用域中多多 `.cc`、214521、蜡笔备用和花卷备用出现规范候选，其中 4 个完成详情请求，但均未做作品身份、转存和 5 秒解码验收，全部保持关闭；木偶两个备用域断连，木偶 `.asia` 无安全详情路径，八零两个备用域返回 520。快映/闪电/虎斑和其余协议变体仍待逐站验证，XBPQ 保持未启用
- [x] P5：候选仍进入既有身份/季集/文件核验；后端和 WebUI 已展示能力矩阵、成功率、EWMA、P95、partial、429、限流/验证、重定向和最近状态；前端门禁、配置 CAS、API/兼容与脱敏回归通过。
- [/] P6：one 上最新源码快照的 Python 3.12 `make test-offline` 已通过，共 63 个脚本组、824 项（5 项跳过），退出码为 0；115 项 Spider/FongMi/benchmark/search 定向回归也全部通过。新增 `tests/test_playback_decode.py` 生成 6 秒本地 MP4，经本机 OpenList Range 来源和 `/media/{transfer_id}` 路径取回后，由 FFmpeg 解码前 5 秒；这只验证本地 Range/解码链，不证明真实分享源可用。3.6.4 已完成受限生产部署和 1 个 Spider 节点 CAS 启用，但不改变 P6 的真实基准门槛。
  - 新增 `tools/spider_canary.py` 与 16 项离线 MockTransport 回归；工具强制显式选择已关闭 HTTPS 原生节点，逐站串行执行一页搜索和最多一条详情，禁止重试、重定向、夸克请求、云写、Cookie/Authorization 和远程规则。
  - 最新源码快照在 one 上用 `uv build --sdist --wheel` 构建成功；wheel/sdist 均在 CPython 3.13 新建非 editable venv 安装，Spider 导入检查和 `tests/verify_installed.py 3.6.3` 均通过。最终包 SHA-256 以本轮构建命令输出为准，避免把会随文档变化的自引用 hash 写入 sdist。
  - 2026-12-03 one 低频探测覆盖 20 个候选站点，最多每站一页搜索和一条详情，总夸克请求数为 0；结果已写入站点台账。3.6.4 的《庆余年》样本候选来自 `pansou_local`，`panws_labi_mmpanpan` 在该轮为早停/零候选，不能写成 Spider 产出。30 样本真实基准仍缺人工审核真值集；真实站点 DSL 规则、其余站点覆盖、候选身份核验、转存及真实媒体解码至少 5 秒的 Spider 专项验收仍未完成。P6 和整体 Spider parity 因此仍未完成。

每完成一个阶段，都必须先运行该阶段的测试并更新本文件状态；未通过验证不得勾选，也不得把工作区实现描述为生产已启用。
