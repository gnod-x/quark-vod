# 搜索插件与存储边界

搜索配置可选择内置 provider、内置 Spider 适配器，或显式安装的可信扩展及其 HTTP 端点。JSON 不包含可执行代码；使用内置 Spider 无需另行安装站点插件。
所有结果只是候选，作品、年份、类型、季集、相对目录和画质仍由公共 `ShareInspection` 核验，精确保存不由搜索插件执行。4.0.0 支持夸克及阿里、115、天翼、百度原生驱动，四个新盘默认关闭；核心只保留已启用且支持分享检查的网盘候选，搜索 JSON 不会安装或授权网盘。
无配置、网络不完整、当前节点无结果都不能描述为全网无源。当前新盘验证仍为合成 fixture，未宣称真实保存和播放通过。

## 配置与快照热重载

显式设置 VOD_SEARCH_CONFIG，UTF-8 JSON 最大 256 KiB，顶层只能有整数 version=1
和 nodes 数组。完整的默认禁用配置见 [search.example.json](../../examples/search.example.json)。

- nodes 最多 32 项，id 唯一，符合 [A-Za-z][A-Za-z0-9_.-]{0,63}。
  旧 key 可兼容，和 id 同时提供时必须一致。name 最多 100 字、不含控制符，默认 id。
- provider 默认 html；内置为 html/json/tg_web/pansou/fongmi/spider。enabled 必须是布尔值，
  默认 true；禁用节点可以暂存未安装的 provider。
- base 必须是 HTTP(S) URL，无用户名、密码、query、fragment、空白或控制符，
  最长 2048 字；私网目标由可信管理员审核。tg_web 默认 https://t.me。
- timeout 是 0.1～7 秒有限数字，默认 4；拒绝布尔值。
  首次缺失配置且设置 `VOD_DEFAULT_PANSOU_URL` 时，自动初始化的 `pansou_local` 节点显式使用 5.5 秒；已有配置不被覆盖。
- path 必须是最长 1024 字的站内绝对路径，不接受 //、空白、query 或 fragment；
  默认 /search，pansou 默认 /api/search，fongmi 默认 /api.php/provide/vod；
  Spider 按适配器选择默认路径：panwebshare 为 /index.php/vod/search.html，
  CMS JSON/XML 为 /api.php/provide/vod。query_param 默认 q（fongmi/Spider 默认 wd），符合
  [A-Za-z_][A-Za-z0-9_]{0,63}。
- channels 最多 64 个 Telegram 频道名，不含 @，符合 [A-Za-z][A-Za-z0-9_]{3,63}。
  空列表使用内置 15 项候选。候选名不保证存活或作品覆盖，运维者需实测替换。
- categories 最多 32 项、每项 80 字，表示分类亲和。调用 search_report(category=cat)
  时保留匹配节点和未设分类的通用节点；未传分类时使用全部启用节点。
- 未知字段、坏值、重复 ID 拒绝整份配置。关闭全部源使用合法空 nodes，不删除文件。

registry 按设备号、inode、mtime_ns、size 检测修改，完整解析后切换不可变快照；
同次多变体请求保留同一快照。文件坏或不可读保留最后有效快照、报告 configuration_error
及 partial；首次无配置返回 configured=false、partial=true。fingerprint 包含节点语义、
顺序、channels/categories，不受 JSON 格式化影响。建议临时文件+os.replace，容器
挂载整个配置目录，以便更换 inode 仍可见。

## 六个内置 provider

### html

起始请求 /index.php/vod/search.html?wd=编码词。最多 3 页，响应最多 2 MiB；
下一页与详情必须同源，支持 /index.php/vod/detail/id/N.html、/voddetail/N.html、
/vod/N.html、/detail/N.html、/play/N-N-N.html。默认最多 24 个详情（上限 30），
每节点 2 路详情并发；每页详情可以产生多个分享。

HTTP 200 页面若含验证码、搜索太频繁、安全验证、Just a moment 或
cf-browser-verification 且无有效详情/分享，记为错误并参与熔断，不作成功空结果。
搜索页成功、仅 1～2 个边缘详情失败且已产出至少 8 条时记 degraded，允许有效缓存；
其他不完整枚举仍是 partial，不能当作否定片源证据。

### json

发送 GET base+path?query_param=编码词。响应为对象，items 为数组，每条 name
最多 1000 字、share_url 最多 4096 字；可以附带布尔 partial。
格式损坏计错误；未识别、未启用或不支持分享检查的网盘链接被过滤，不作为来源 HTTP 故障。超过 limit
标 truncated。该 provider 不猜测第三方分页。

### tg_web

无需登录或 Bot token，请求 base/s/channel?q=编码词，最多同时 4 个频道。
按 tgme_widget_message_wrap 分块读取消息正文、链接、提取码和 time datetime，
候选保留 published_at；不混用其他消息标题。最多 2 个频道失败且结果至少 8 条可
降级为 degraded，其余错误仍是 partial。配置示例含 15 个候选频道，必须实测筛选。

### pansou

POST base+path，默认仅夸克时请求体为 `{"kw":"关键词","cloud_types":["quark"],"res":"merge"}`；`cloud_types` 会按当前启用且支持检查的驱动生成，映射如下：

| 应用驱动 ID | PanSou 类型 |
| --- | --- |
| `quark` | `quark` |
| `alipan` | `aliyun` |
| `p115` | `115` |
| `cloud189` | `tianyi` |
| `baidu` | `baidu` |

接受 `data.merged_by_type` 各盘分桶、`data.results[].links` 或兼容 `items`，提取 name/title/note/content、url/link/share_url、password/pwd，并按启用能力核验候选。上游 code 非 0/200 视作失败，不回传上游错误正文。

All-in-One 的 PanSou 侧车默认接受 `quark,aliyun,115,tianyi,baidu`，可通过 `PANSOU_CLOUD_TYPES` 覆盖。应用每次仅请求已启用且支持检查的网盘；外部侧车或上游若另有限制，仍须核对过滤范围。

PanSou 应独立容器、限制 128 MiB，只暴露可信内部端点。示例 127.0.0.1:8888 仅适合
共享网络命名空间；跨容器应配置实际可信地址。镜像编排由宿主负责。

### spider

这是本项目自研的 Spider 适配层，沿用 `init`、`searchContent`、`detailContent` 的站点
生命周期，并统一分页、截止时间、详情 ID 校验、分享链接提取和候选归一化。配置新增
`spider` 字段，只能选内置白名单适配器；站点 JSON 不携带代码，服务端不下载或执行远程
Jar、JavaScript、Python Spider。当前内置适配器为：

- `panwebshare`：PanWebShare 系搜索页/详情页解析，详情 ID 只接受该节点同源的规范相对路径。
- `panwebshare_hj`：保留独立的 HJ 搜索卡与下载行解析，并兼容已审核的花卷模块卡结构；提取详情行内多个锚点后筛出已启用网盘候选。示例中的两个 HJ 节点默认关闭，候选提取成功不代替作品身份、文件和播放验收。
- `dsl_html`：源码内审核的有限 HTML 规则运行时。当前有一条真实站点规则 `huajuan_mx@1`，管理 API 与 WebUI 可列出该适配器及规则引用；内置规则不代表节点已经启用。
- `cms_json`：type=1 CMS JSON，默认按 `wd/quick/extend/pg` 搜索，以 `vod_id` 调用详情；也可引用源码内审核的有限 JSON 字段路径规则。
- `cms_xml`：type=0 RSS/XML CMS，默认按同一分页与详情协议抓取；拒绝 DTD/ENTITY 声明，也可引用源码内审核的有限 XML 字段路径规则。

适配器共用 HTTP 连接、响应大小、截止时间和不跟随重定向限制。`Spider.request` 统一使用
公共请求模式：在合并客户端默认头与 CookieJar 后删除 Cookie、Authorization，发送时显式
禁用客户端认证和重定向；上游 Set-Cookie 不会带到后续 Spider 请求。详情返回缺项、错 ID、
坏行或挑战页会标记 partial，不会把不匹配详情的标题套到候选上。来源结果仍只是候选，
会继续经过 Quark-VOD 的作品身份、季集和包内文件核验。

内置生命周期基类还提供可选 `homeContent`、`homeVideoContent`、`categoryContent`、
`playerContent`、`playContent`、`action` 和 `localSearch` 接口。CMS JSON/XML 和
PanWebShare/PanWebShareHJ 目前实现首页分类、首页视频和分类分页；其余适配器未声明的能力会显式抛出
`UnsupportedSpiderCapability`，不能当作“搜索无资源”。PanWebShare 首页和分类只读取同源公开页面，
识别审核过的数字分类链接、详情卡和顺序分页，分类筛选保持 unsupported；`localSearch` 只读当前适配器实例的内存索引，不会联网。
`playerContent`/`playContent` 只校验并返回已启用网盘的规范候选，不打开分享页、不解析媒体直链，
也不代替 Quark-VOD 的身份、季集和文件核验。
生命周期搜索入口统一拒绝空关键词、非布尔 quick、非 ASCII/超范围页码；PanWebShare
分页只能按搜索页返回的 next 链顺序推进。候选播放 URL 必须通过源码网盘注册表：使用已登记分享主机、对应 `/s/<分享码>` 或天翼 `/t/<分享码>` 路径，只接受已支持的提取码参数；拒绝端口、内嵌凭据、额外路径、冲突提取码和未知参数。输出为规范分享地址及可选 `#pwd=`，不是媒体直链。
`GET /api/admin/plugins` 的 `spider_capabilities` 逐适配器说明搜索、详情、首页、分类、
本地索引搜索和候选播放接口；`play_resolution=false` 表示不打开分享页或解析媒体直链。
只有源码内 `tier=production` 的规则元数据会出现在管理 API 和 WebUI。

管理台读取 `/api/admin/plugins` 返回的 `spiders` 与 `spider_rules` 只作为能力清单：
规则清单公开 `name`、`version`、`adapter` 三个引用字段，不返回规则正文或内部摘要。
当前清单包含 `huajuan_mx`、版本 `1`、适配器 `dsl_html`；`panwebshare_hj` 继续作为
独立原生适配器显示。API 不接受新增规则、selector 或规则正文。

`apps/server/src/quark_vod/engine/search/spider_dsl.py` 提供声明式解析原语：有限 CSS 子集、按容器分组提取 HTML 行标题与多个链接、JSON/XML 路径、固定 VOD 字段映射、同源相对 URL 模板和公开请求头白名单。规则可使用 GET，或发送
受限 JSON POST：请求头只允许公开表示字段，body 是最多 32 个扁平标量字段、最多 16 KiB，
模板变量仅有 `{keyword}`、`{page}`、`{id}`、`{tid}`，敏感凭据字段名会被拒绝；单次替换不会递归展开用户输入里的花括号。
有限 `id_template` 只从审核过的固定同源详情路径提取标识符，不接受表达式或任意路径匹配。
HTML 的 `all=true` 仅用于分享字段，每行最多选中 30 个节点、合计 16 KiB，超限报错而非
静默截断；详情响应还必须与请求 ID 严格对齐，不能借用另一作品的标题或分享。
Spider 配置与底层共享 HTTP 入口都会拒绝源码注册的全部网盘分享域作为请求目标，搜索层不登录分享、取账号令牌或读取媒体。
它不执行表达式或脚本，不支持 Cookie/Authorization；不会把 `xiaosa.json` 的专用
`csp_*` 规则自动导入或映射为启用节点。
`apps/server/src/quark_vod/engine/search/spider_registry.py` 只接受源码内的
`name/version/adapter/rule` 及分级、审核 origin 声明，在加载时校验 adapter 专属 selector/path、
DSL schema、版本和规则大小，再保存包含分级与 origin 的规范化摘要；解析时按精确版本返回
独立副本。HTML、JSON 与 XML
规则分别由 `dsl_html`、`cms_json` 与 `cms_xml` 执行；文档规则声明 `search/detail.path`、
固定 VOD 字段路径映射、相对 URL 模板及可选页数/partial 路径。当前清单中的
`fixture_cards@1`、`fixture_json_cards@1`、`fixture_json_post_cards@1` 和
`fixture_xml_cards@1` 均属于 `fixture_only`，只用于合成 fixture，不暴露给管理 API/WebUI，
也不能写入持久配置，即使节点禁用或使用 `.invalid` 地址也不例外；仅离线合成快照可使用它们。
真实规则 `huajuan_mx@1` 属于 `production`，固定绑定 `https://www.huanjuanwp.shop`，
其它 origin 在配置校验和运行前都会拒绝。配置只能通过 `spider_rule` 与
`spider_rule_version` 引用这类源码白名单规则，不能覆盖 selector、origin 或请求模板。
注册表没有文件、网络、管理 API 或搜索配置注入入口。新增真实规则必须有独立脱敏合成
fixture、安全回归和严格低频搜索加首条详情的真实证据，完成源码审核后才能加入。

本轮花卷原生解析以《爱你》获得 16 条搜索行、首条详情 1 个规范夸克候选；该已通站点
以唯一补测词《庆余年》验证 `huajuan_mx@1`，获得 3 条搜索行，首条详情 ID 对齐率 1.0、
2 个规范候选。该结果只证明公开协议与候选提取；作品身份、文件可用性和播放仍待独立核验。
其它候选未达到新增真实 DSL 的门槛，本轮没有凑出额外生产规则；2–3 条真实 DSL 的阶段目标
尚未达到。

候选配置模板 [`spider-cms-catalog.example.json`](../../examples/spider-cms-catalog.example.json)
和 [`spider-panwebshare-catalog.example.json`](../../examples/spider-panwebshare-catalog.example.json)
均默认关闭，避免未经核验的节点自动请求；PanWebShare 模板当前列出 19 个 HTTPS 审查候选
（17 个 `panwebshare`、2 个 `panwebshare_hj`），清单包含失败或待核验项，不是可靠性排名。
[`spider-dsl-catalog.example.json`](../../examples/spider-dsl-catalog.example.json) 仅列出默认关闭的
花卷 DSL 节点。当前本地 `xiaosa.json` 快照有 115 个条目（109 个 type=3、6 个 type=1）；PanWebShare 家族包含 6 个
`csp_PanWebShare` 和 1 个 `csp_PanWebShareHJ`，没有八零条目；示例中的八零候选来自历史
独立审查。type=3 条目多数使用专用 `csp_*`，不能仅凭 `api/ext` 自动转换成 Spider。新增某站前须为它
实现并验证具名适配器。6 个标准 CMS JSON API 可用 `cms_json` 搜索，但搜索有返回不代表
详情包含当前启用盘的分享；逐站测速并核实候选后再启用。旧 `fongmi` provider 仍为 type=1 JSON
兼容入口，现有配置可继续使用。

## 并发、截止时间、健康度与缓存

在 `engine/search/` 中，`panshare_matrix.py` 调度节点、记录健康状态并管理结果缓存。`search_plugins.py` 校验配置，`search_providers.py` 和 `search_spiders.py` 执行查询。配置与 Spider 执行共用 `spider_adapters.py` 中的适配器和能力表。连接池、任务槽、错误分类、分享链接提取和翻页解析由 [search_runtime.py](../../apps/server/src/quark_vod/engine/search/search_runtime.py) 统一持有。测试拦截适配器的 HTTP 请求时替换该模块的 `_http_request`。

HTTP 使用按 origin 隔离 CookieJar 的持久 httpx.Client，最多 64 origin，
每 origin 最多 4 个 Keep-Alive 连接、全局 24 HTTP 槽。旧非 Spider provider 保留原池行为；
Spider 公共请求在发送前移除凭据并禁用客户端认证，仍复用同一连接和 HTTP 槽。
原生 PanWebShare 的首页、分类、搜索和详情遇到挑战标记即停止，即使响应夹带有效卡片或分享链接，也不继续解析、记入本地索引或请求详情。
单响应最多 2 MiB，
连接/读取/总读取均有预算，不跟随任何跳转或自动解浏览器挑战。301/302/303/307/308
保留原始 http_status 与 redirect=true，绝不请求 Location 或回传其内容。TG 多频道报告
还保留 http_status_counts，混合成功/失败不会将已见 302 抹成 0。0 只代表没有可用状态，
不代表已经证明上游未响应。

矩阵最多 2 组同时搜索，每组默认及硬上限均为 5 节点；直接调用矩阵默认硬上限 22 秒。
派发按 `pansou`、`spider`、`html`、`tg_web`、`json`、`fongmi` 及扩展 provider 轮询，
同一 provider 内保留配置顺序。配置末尾的首个 Spider 能在首轮获得名额，不会被前面
同一 provider 的多条旧节点占满首批槽。
高层调用传入共享绝对截止，取得搜索槽前的排队时间也计入预算，不在排队后重新计时。
槽等待最多 2 秒且不超过剩余预算；失败保留每个未执行节点的 SearchCapacity 或
SearchDeadline 诊断，不能当作成功空结果。
完整搜索、子详情及插件共用最多 64 个 daemon 任务。超时返回 ProviderTimeout
并释放搜索槽；Python 无法安全强杀可信插件，挂起任务占用有限槽直到退出，
不会无界建线程。容量耗尽后失败关闭，插件仍须自行遵守请求超时和退出条件。

节点连续 3 轮错误或 partial 熔断 300 秒，到期仅放行一个 HALF_OPEN 探测，
成功闭合、失败重新冷却。健康度按配置语义隔离，保留 EWMA 延迟、最近 256 次完成请求的
P95、候选数和计数；partial、限流、HTTP 429、重定向分别累计，并返回最近一次状态码与标志。
node_health() 只返回脱敏摘要，以及最多 2048 条事件计算的 24 小时成功率。上述采样在
进程内存中，不是持久历史；配置变更或进程重启后会重新采样。
调用方整轮预算耗尽、排队到期或本地容量不足不惩罚上游健康；budget_exhausted
诊断和 budget_exhaustions 计数保留，不增加节点连续失败。节点自身较早发生的超时、
明确 HTTP 错误、重定向或反爬仍计失败并可熔断，避免把真正坏源永久视作健康。

高层 search_report 最多规划 16 词：中文季号、紧凑中文、Sxx、阿拉伯季号、
Unicode/独立 ASCII 罗马数字、年份以及调用方传入的多语别名。
首批并发前 2 词，每词最多 6.5 秒；不足才补剩余词，每词最多 7 秒、两路。
所有阶段共享默认 7.5 秒整轮预算：查询、排队与补召回不会各自获得新一轮时间。
这以潜在 partial 和候选覆盖下降换取前台延迟边界，不代表 95% 召回或完整来源复核。
至少 5 个标题得分 ≥85 的候选且其中有匹配标题标注 4K，才满足候选阈值。
当启用了至少两个独立节点且仍有节点排队或在途时，还要求匹配候选来自至少两个不同
节点 ID；同 provider 的不同节点可分别计数，重复查询与 `daily_hot` 不增加来源数。
只有一个符合分类的启用节点，或其他节点已经全部完成时，保留单源终止能力。
候选合并保留内部 `source_names` 标题到节点证据，某节点的高分标题不能给另一节点的
无关标题记分，也不能借用无关标题的 4K 标签。矩阵与外层查询聚合都设门禁；deadline
仍可截断等待，预算耗尽后不会改记为 sufficient 早停，已有实质节点故障仍保留 partial。

需要更完整复核时，Python 调用方显式使用
search_report(title, ..., deadline_seconds=22)。deadline_seconds 接受 0.05～22 的有限
int/float，拒绝布尔值、字符串、NaN、Infinity 和范围外值；None 使用默认 7.5 秒。
这只是较长预算，不保证每个上游历史资源都可枚举；当前没有新增环境变量或 HTTP 参数。

queries 与 planned_queries 区分已派发和计划；unexecuted_queries 列出尚未派发的词，
query_reports 逐词保留 status/partial，incomplete_queries 列出已报告不完整的查询。
已收到的候选保留；预算耗尽返回 deadline_exhausted=true、partial=true 及
SearchDeadline/ProviderTimeout 节点诊断，budget_seconds 是请求的整轮预算。
节点附带 query 以区分不同词的诊断。提前达到候选阈值可以 early_stopped=true，
未执行词仍显式列出，但不宣称完成全网搜索。审计遇到 deadline 截断或其他 partial
绝不能持久化“无源”否定结论，应保留待复核状态并视需要显式采用 22 秒深搜。

trusted_initial_alias 使用 pypinyin，只在候选明确年份与唯一 SxxExx 同时吻合时
提供拼音首字母辅助。缩写不能放宽年份、季集或异名冲突，最终仍须转存身份核验。

分享归一化保留网盘、分享 ID 与提取码身份边界，不把不同盘的同名 ID 或不同提取码的身份记忆混用；候选保留标题、来源及标题来源对应，返回前过滤 dead_sources。
内存 128 项真 LRU（命中移动到末尾），磁盘原子写入。键隔离配置、分类、分页、
limit、截止预算、早停模式及启用网盘/账号配置摘要，不将原始凭据写入缓存键。非空且非 partial 缓存 1800 秒，空或 partial 45 秒。
显式大于默认快搜预算的高层调用会读取但绕过 partial 缓存并重新请求来源；
不会让快搜短预算的 partial 阻止 22 秒深搜复核。完整缓存仍可复用。
达到页数或候选上限会统一视为 partial 并缩短 TTL；degraded 单独不缩短 TTL；
配置错误即使命中缓存也标 partial。旧格式缓存按源码版本标记失效，不作为当前启用配置的结果证据。

节点报告只保留 node/provider、pages/details/errors/candidates/result_state/seconds、
truncated/partial/degraded、http_status/redirect/http_status_counts/rate_limited 等安全字段，不返回上游 URL、
异常正文或任意自定义插件字段。`result_state` 为 `found`、`not_found`、`partial` 或
`unavailable`，用来区分本节点完整空结果、部分结果与请求未完成；提前停止时尚未启动的节点标为
`skipped`。这些状态只描述本轮与本节点，不代表全网结论。整组新增 degraded_nodes 和 early_stopped。

## 逐站低频 canary

`tools/spider_canary.py` 只读取显式传入的关闭状态 HTTPS 候选目录，支持原生适配器及
源码内已审核的 `production` DSL 引用，不加载生产搜索配置或远程规则。每站最多一页搜索，
必要时只请求首条安全详情；站点之间及搜索到详情之间每次请求至少间隔 3 秒，严格串行，
0 重试、0 跟随重定向，遇 429、任何 3xx、挑战页、超时或断连立即停止该站。
低频休眠与单站网络 deadline 分离：休眠计入审计墙钟耗时，但不挤占最多 14 秒的单站
网络预算；单请求仍受节点 timeout 约束且最多 7 秒。报告分别记录网络与 pacing 耗时。
不访问网盘分享、不登录、不云写，不记录完整分享 URL、口令或凭据；HTTP 200 和候选数量
不代替文件可用性。各站实测及淘汰原因见[站点台账](../archive/verification/spider-site-catalog.md)。

## 管理与可信 Python 插件

GET /api/admin/plugins、POST /api/admin/plugins/reload 继续强制 Bearer，
reload 失败返回 422 且保留快照。公开摘要不包含 base/path 或凭据。

安装包通过 quark_vod.search entry point 提供 fetch(node, keyword, limit, max_pages)，
返回 (items, report)，其中 items 是最多 1200 条 name/share_url 字典，report 包含
errors/pages/details/truncated/partial。node 包含配置及内部截止提示，
插件不可依赖内部字段。核心覆盖 source、校验字段并脱敏报告。

仅 VOD_SEARCH_PLUGINS 显式列出的 provider 尝试加载，不得覆盖六个内置 provider；
失败只记录 entrypoint_load_failed，同进程不重试。代码安装/更新需要重启。
此为可信代码接口而非沙箱：插件可以使用进程文件、网络与凭据，只能安装可信包。

## 网盘驱动、公共转存与存储接口

搜索 provider、网盘原生协议与挂载存储使用不同接口：

- 搜索内置 provider、Spider 和可信 `quark_vod.search` entry point 只提供候选，不能通过搜索 JSON 安装驱动、授予账号权限、执行保存或返回客户端可执行的转存 payload。
- `Drive` 协议承接分享检查、原生授权、目录与精确文件操作；`DrivePaths` 描述账号对应的写入与播放命名空间。夸克接口位于 `quark_drive.py`，四个新盘由各自适配器实现，均默认关闭。
- 公共 `TransferService` 继承 `ShareInspection` 的查包与精确文件选择逻辑，负责作品锁、保存意图和恢复分发。各盘统一使用 `TransferService(drive)`，原生操作显式经 `service.drive` 调用。
- 新任务按分享所属盘选驱动；恢复、播放和删除按持久 `pan_type` 与新盘不可变 owner 选择账号、原生根目录和读写映射。仅历史空 `pan_type` 兼容夸克，未知或禁用驱动不回退，跨盘换源明确拒绝。

`QuarkDrive` 接收注入的 OpenList 客户端，调用 `mkdir(write_path)`、`remove(write_path)`、`direct_url(playback_path)` 和 `refresh_path_tree(playback_path)`；实际路径由对应驱动的命名空间转换。刷新只是最佳努力提示，不能证明对象存在；删除未确认时保留远端路径与待清理状态。

OpenList 的可用挂载不能替代原生账号授权或分享保存协议。新盘设置使用 `DATA_DIR/drive-settings.json`，任务归属保存在 `DATA_DIR/drive-owners/` 整树；这两者与 SQLite 和实际状态库绝对路径共同构成恢复边界，详见[安装与备份](../quickstart.md)和[迁移指南](../user/unified-migration.md)。

实现入口见 `apps/server/src/quark_vod/engine/drives/drive_protocol.py`、`sessions.py`、`transfer.py`、`drive_common.py` 与 `openlist_client.py`；各盘授权和限制见[阿里](../providers/alipan.md)、[115](../providers/p115.md)、[天翼](../providers/cloud189.md)、[百度](../providers/baidu.md)。

## 验证

搜索专项使用 loopback HTTP、临时状态和合成分享，覆盖 TG/PanSou 协议与提取码、启用盘候选筛选、分享身份隔离、Spider 凭据隔离、软拦截、熔断半开、硬截止、排队预算、多变体、重定向拒绝、LRU、来源多样性早停、5 槽公平派发、S00 和强证据缩写。网盘专项另行验证各自协议、保存结果不明时的恢复、精确删除、私密配置与 owner 保护，仍不使用真实账号。

源码验证按 Makefile 的独立子进程门禁执行 `make test-offline`，前端改动另执行类型、测试、构建和资源检查；包改动需 wheel/sdist 的仓库外非 editable 安装及受限容器核验。验证结果必须对应当前候选源码，不能用旧发行包证据代替。

4.0.0 的四个新盘默认关闭。当前合成 fixture 不能证明真实账号的保存、删除、OpenList 字节读取或设备播放已验收；真实 30 作品召回率、P95、外挂字幕落盘与生产 TG/PanSou 连通也须独立实测，未达目标时报告实测值。
