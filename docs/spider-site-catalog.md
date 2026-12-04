# Spider 站点接入台账

该台账区分“协议可访问”“搜索/详情解析成功”和“确实产出夸克候选”。候选仍需通过作品、年份、季集、版本及文件核验。模板中的未验节点均关闭，不代表生产启用。

## 标准 CMS JSON

| 节点 | Host | Adapter | 最近验证 | 当前结论 |
| --- | --- | --- | --- | --- |
| `cms_sdzyapi` | `sdzyapi.com` | `cms_json` | 2026-12-03 one 低频单页探测（“爱你”） | HTTP 200、18 bytes、`text/html`，JSON 解析失败；未取详情，不能判为无资源，默认关闭 |
| `cms_ikun` | `ikunzyapi.com` | `cms_json` | 2026-12-03 one 单页搜索+首条详情（“爱你”） | 搜索返回 20 行、详情 HTTP 200；详情体未发现规范夸克候选；未访问夸克，不能判为全网无源，默认关闭 |
| `cms_baofeng` | `bfzyapi.com` | `cms_json` | 2026-12-03 one 单页搜索+首条详情（“爱你”） | 搜索返回 20 行、详情 HTTP 200；详情体未发现规范夸克候选；未访问夸克，不能判为全网无源，默认关闭 |
| `cms_kuaiche` | `caiji.kuaichezy.org` | `cms_json` | 2026-12-03 one 低频单页探测（“爱你”） | HTTP 200、18 bytes、`text/html`，JSON 解析失败；未取详情，默认关闭 |
| `cms_tianya` | `tyyszy.com` | `cms_json` | 2026-12-03 one 低频单页探测（“爱你”） | HTTP 200、18 bytes、`text/html`，JSON 解析失败；未取详情，默认关闭 |
| `cms_liangzi` | `cj.lziapi.com` | `cms_json` | 2026-12-03 one 单页搜索+首条详情（“爱你”） | 搜索返回 20 行、详情 HTTP 200；详情体未发现规范夸克候选；未访问夸克，不能判为全网无源，默认关闭 |

候选配置：[spider-cms-catalog.example.json](../examples/spider-cms-catalog.example.json)。初始 one canary 覆盖 6 个 CMS 和 5 个 PanWebShare/HJ 候选，共 11 个站点；每站只发一页搜索请求，只有解析到列表行的站点才追加首条详情请求，未重试且未跟随重定向，总共 0 次夸克请求。上述结果只记录协议、列表和首条详情观察，不能推断全网无源。协议通过但没有夸克候选的节点不能标记为 `quark_usable`。

## PanWebShare 系

本地 `xiaosa.json` 统计到 7 个 `csp_PanWebShare` 与 1 个 `csp_PanWebShareHJ`：快映、木偶、闪电、多多、蜡笔、八零、虎斑、花卷。它们的 `ext` 含不同站点参数或备用地址；本项目只把站点类型映射到独立 Python 适配器，不导入或执行 `ext`。示例目录当前列出 14 个 HTTPS 候选（12 个 `panwebshare`、2 个 `panwebshare_hj`），全部默认关闭；未列为已验证的来源仍需独立低频测试。

| 节点候选 | Host | Adapter | 最近验证 | 当前结论 |
| --- | --- | --- | --- | --- |
| `panws_labi_candidate` | `www.fmcf.fun` | `panwebshare` | 2026-12-03 one 单页精确探测（“爱你的基蒂”） | HTTP 200、24,109 bytes；本轮只做搜索状态探测，未取详情、未访问分享，不能据此判为无资源；默认关闭 |
| `panws_duoduo_candidate` | `tv.yydsys.top` | `panwebshare` | 2026-12-03 one 单页 GET（“爱你”） | HTTP 403；未重试、未取详情，默认关闭 |
| `panws_muou_candidate` | `www.muou.site` | `panwebshare` | 2026-12-03 one 单页 GET（“爱你”） | HTTP 302，未跟随重定向；未解析页面、未取详情，默认关闭 |
| `panws_baling_candidate` | `woog.nxog.eu.org` | `panwebshare` | 2026-12-03 one 单页 GET（“爱你”） | HTTP 200、35,325 bytes；本轮未解析出可安全确认的详情路径，未取详情，默认关闭 |
| `panws_huajuan_candidate` | `www.hjzhencai.top` | `panwebshare_hj` | 2026-12-03 one 单页 GET（“爱你”） | 连接被 `ConnectionResetError` 中断；未重试、未取详情，默认关闭 |
| `panws_duoduo_cc_candidate` | `tv.yydsys.cc` | `panwebshare` | 2026-12-03 one 低频单页搜索+首条详情（“爱你”） | 搜索 HTTP 200、详情 HTTP 200；发现 1 个规范夸克候选，但尚未完成作品/年份/季集/版本/文件身份核验，默认关闭 |
| `panws_duoduo_214521_candidate` | `tv.214521.xyz` | `panwebshare` | 2026-12-03 one 低频单页搜索+首条详情（“爱你”） | 搜索 HTTP 200、详情 HTTP 200；发现 1 个规范夸克候选，但尚未完成身份核验，默认关闭 |
| `panws_muou_123_candidate` | `123.666291.xyz` | `panwebshare` | 2026-12-03 one 单页 GET（“爱你”） | `RemoteDisconnected`；未重试、未取详情，默认关闭 |
| `panws_muou_666_candidate` | `666.666291.xyz` | `panwebshare` | 2026-12-03 one 单页 GET（“爱你”） | `RemoteDisconnected`；未重试、未取详情，默认关闭 |
| `panws_muou_asia_candidate` | `www.muou.asia` | `panwebshare` | 2026-12-03 one 单页 GET（“爱你”） | HTTP 200、5,188 bytes，但未解析出安全详情路径，默认关闭 |
| `panws_baling_ogkk_candidate` | `ogkk.nxog.eu.org` | `panwebshare` | 2026-12-03 one 单页 GET（“爱你”） | HTTP 520；未重试、未取详情，默认关闭 |
| `panws_baling_430520_candidate` | `woog.430520.xyz` | `panwebshare` | 2026-12-03 one 单页 GET（“爱你”） | HTTP 520；未重试、未取详情，默认关闭 |
| `panws_labi_mmpanpan_candidate` | `www.mmpanpan.site` | `panwebshare` | 2026-12-03 one 低频单页搜索+首条详情（“爱你”） | 搜索 HTTP 200、详情 HTTP 200；发现 1 个规范夸克候选，但尚未完成身份核验，默认关闭 |
| `panws_huajuan_shop_candidate` | `www.huanjuanwp.shop` | `panwebshare_hj` | 2026-12-03 one 低频单页搜索+首条详情（“爱你”） | 搜索 HTTP 200、详情 HTTP 200；发现 1 个规范夸克候选，但尚未完成身份核验，默认关闭 |
| 快映（本地 type=3 条目） | 仅 HTTP 备用域 | `panwebshare` | 未探测 | HTTP 明文候选不放入 HTTPS 模板；站点类型可映射，仍未验证 |
| 闪电（本地 type=3 条目） | 仅 HTTP 备用域 | `panwebshare` | 未探测 | HTTP 明文候选不放入 HTTPS 模板；站点类型可映射，仍未验证 |
| 虎斑（本地 type=3 条目） | 仅 HTTP 备用域 | `panwebshare` | 未探测 | HTTP 明文候选不放入 HTTPS 模板；站点类型可映射，仍未验证 |

候选配置：[spider-panwebshare-catalog.example.json](../examples/spider-panwebshare-catalog.example.json)。本轮新增 9 个备用域后，累计覆盖 6 个 CMS 和 14 个 PanWebShare/HJ 候选，共 20 个候选站点。新增备用域仍按每站最多一页串行 GET，并只对解析到安全详情路径的站点请求一条详情；无重试、未跟随重定向，累计夸克请求数为 0。详情中出现规范夸克候选只代表解析成功，不代表作品身份或可播放已核验；同一站点的备用域不并发探测，HTTP 明文站点不进入此 HTTPS 候选模板。

## 尚未接入的专用 `csp_*`

- 当前本地 `xiaosa.json` 快照统计 116 个条目：6 个 type=1 与 110 个 type=3；type=3 包含大量专用 APP/API、Bilibili、短剧、磁力、音频和影视 HTML 解析器。没有按 `api`/`ext` 字段猜测或自动导入。
- 两条 XBPQ 规则目前不适合 Quark 搜索自动接入：番社没有显式关键词搜索 URL；果果短剧只有分类 URL 模板。未确认搜索契约前保持 `catalog_only`。
- 依赖登录、动态签名、验证码、远程 Jar/JavaScript/Python、加密或解混淆的站点不会被通用 DSL 绕过，也不应作为默认启用搜索节点。

## 探测和启用门槛

1. 每个站点单独串行验证；每轮最多一页搜索和一条必要详情，不自动重试。收到 429、挑战页或重定向时立即停止该站点。
2. 不访问 `pan.quark.cn`，不登录夸克，不转存，不触发云写。
3. 低频 canary 的固定预算字段为 `max_search_pages=1`、`max_details=1`、`retries=0`、`follow_redirects=false`、`quark_requests=0`；它与通用搜索入口的最多 3 页、批量详情和节点并发预算分开，不能用后者证明站点可接入。
4. 记录 `site_id`、host、adapter、查询词、搜索 HTTP 状态/内容类型/响应字节/耗时、搜索行数、是否取详情、详情 HTTP 状态/内容类型/响应字节/耗时、详情 ID 匹配率、候选数、partial、重定向/限流标志、停止原因和 fixture 版本。候选只写数量或脱敏指纹，不写原始分享地址、提取码、Cookie、令牌或其他凭据。
5. 只有搜索和必要详情完整、详情 ID 100% 对齐、存在规范夸克候选且 Quark-VOD 身份核验通过，才能标记 `quark_usable`；重定向、挑战页、429、超时、连接中断、协议解析失败、详情缺失/错配、身份核验失败、访问夸克分享、云写或 fixture 冒充真实记录，均拒绝启用并保留 `partial`/`unavailable` 原因。列表一页无候选不能推断全网无源。
6. 生产 Spider 启用仍需独立部署授权。本工作区的模板和代码不会改写宿主配置。

## 固定预算 canary 工具

[`tools/spider_canary.py`](../tools/spider_canary.py) 将上述探测预算落实为独立入口。它只读取显式给出的候选目录，要求逐个指定 `--site`；仅接受已关闭的 HTTPS 原生 CMS JSON/XML、PanWebShare 和 PanWebShareHJ 节点，不读取生产搜索注册表，不接受动态规则、脚本、凭据、请求头或代理参数。多个站点按指定顺序完整串行执行，每站最多一页搜索和一条必要详情，不使用通用搜索的详情线程池，不跟随任何 `3xx`，也不重试。每次 HTTP 请求使用独立客户端，禁用环境代理并避免把搜索响应的 Cookie 带入详情请求；响应体上限为 2 MiB，整站受截止时间约束。

下面命令会对明确选择的候选发起真实网络请求；`--fixture-version` 是本次审核使用的 fixture 版本标签，不能单独证明站点已通过验收：

```bash
python3 -B tools/spider_canary.py \
  examples/spider-panwebshare-catalog.example.json \
  --site panws_duoduo_cc_candidate \
  --keyword '爱你' \
  --fixture-version spider-fixtures-v1
```

JSON 报告只保留站点 ID、host、adapter、查询词、节点指纹、fixture 标签、固定预算、搜索/详情 HTTP 元数据、解析行数、详情 ID 匹配率、候选数量和安全停止原因；上游标题、详情 ID、响应头、异常文本、原始分享链接与口令均不输出。`quark_usable` 和 `identity_verified` 固定为 `false`。目录校验还会拒绝 localhost、非公网字面 IP、夸克域名、端口和动态规则；不会做 DNS 解析。退出码 `0` 仅表示本次协议探测完整结束（也可能没有候选），`3` 表示至少一站 partial/unavailable，`2` 表示输入格式错误；任何结果均不会启用节点。离线测试使用 `httpx.MockTransport`，覆盖预算、串行顺序、Cookie 隔离、重定向/429/挑战停止、超时、响应上限、错配详情和脱敏，不访问外网或夸克。
