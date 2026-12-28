# Spider 站点接入台账

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

2026-12-04 Phase C 源码审查记录。3.6.4 已公开发布，生产仍是原配置的 9/9 搜索节点、其中 1 个 Spider；本轮没有修改生产配置、升版或重启。协议提取成功只证明拿到候选字符串，未访问分享、未核验文件，也不等于可播放或 `quark_usable`。

## 本轮固定预算与结果

所有候选严格串行，0 重试、0 跟随重定向；搜索与必要详情、不同站之间均至少休眠 3 秒。每站最多一页搜索和首条详情；仅已通的花卷按授权补测一个不同词。共 **13 个 host、14 次 canary、17 次 HTTPS 请求（14 搜索、3 详情）**，夸克请求、登录、转存和云写均为 0。发生超时、断连、非成功状态、重定向或挑战立即停该站，没有请求备用路径或重试。

本轮节点 timeout 显式为 7 秒；单站有效网络预算上限 14 秒，实际休眠不挤占预算，预算不会在详情前重置。同步 HTTPX 的 socket/DNS 阻塞受底层超时约束；如超时后才交付响应，工具立即拒绝解析，不能把已见 HTTP 200 当作完成。此 canary 预算与前台整轮 7.5 秒搜索预算分开。

| 站点 / Host | 协议或规则 | 查询 | 搜索 HTTP / 行数 | 首条详情 HTTP | 规范夸克候选 | 本轮结论 |
| --- | --- | --- | --- | --- | --- | --- |
| 花卷 `www.huanjuanwp.shop` | 原生 `panwebshare_hj` | 爱你 | 200 / 16 | 200 | 1 | 搜索与详情完整、ID 对齐；通过协议门槛 |
| 花卷 `www.huanjuanwp.shop` | `dsl_html` / `huajuan_mx@1` | 庆余年 | 200 / 3 | 200 | 2 | 已通站唯一补测词；真实 DSL 跑通、ID 匹配率 100% |
| 蜡笔 `www.fmcf.fun` | 原生 `panwebshare` | 爱你 | 200 / 10 | 200 | 1 | 独立网络预算下完成；保留原生适配器 |
| 蜡笔备用 `www.tvpanpan.site` | 原生 `panwebshare` | 爱你 | 无状态 / 0 | 未请求 | 0 | 连接失败，停止；不推荐新增启用 |
| 快映 `xsayang.fun` | 原生 `panwebshare`，仅 HTTPS | 爱你 | 无状态 / 0 | 未请求 | 0 | 超时，停止；不回退 HTTP |
| 虎斑 `xhban.xyz` | 原生 `panwebshare`，仅 HTTPS | 爱你 | 无状态 / 0 | 未请求 | 0 | 超时，停止；不回退 HTTP/端口备用 |
| 闪电 `sd.sduc.site` | 原生 `panwebshare`，仅 HTTPS | 爱你 | 无状态 / 0 | 未请求 | 0 | 连接失败，停止 |
| 闪电 `oo.sduc.site` | 原生 `panwebshare`，仅 HTTPS | 爱你 | 无状态 / 0 | 未请求 | 0 | 连接失败，停止 |
| 二小盘 `www.2xiaopan.one` | 公开 HTML GET 契约审查 | 爱你 | 200 / 未完成解析 | 未请求 | 0 | 读取越过单请求 deadline 后拒绝；不重试，不注册规则 |
| 搜搜 `sousou.pro` | 公开结构化 JSON GET 契约审查 | 爱你 | 567 / 0 | 未请求 | 0 | 非成功 HTTP，停止；不注册规则 |
| 云搜 `yunsou.xyz` | 公开 HTML GET 契约审查 | 爱你 | 无状态 / 0 | 未请求 | 0 | 连接失败；文档还显示候选主要在 JS 字符串，未解析/执行 JS |
| 海搜 `haisou.cc` | 公开结构化 JSON GET 契约审查 | 爱你 | 无状态 / 0 | 未请求 | 0 | 连接失败，停止；不注册规则或构造候选 |
| 蜡笔现用域 `www.mmpanpan.site` | 原生 `panwebshare` | 爱你 | 200 / 0 | 未请求 | 0 | 本页没有可解析结果；不推断全站无源，不新增推荐 |
| 多多 `tv.yydsys.cc` | 原生 `panwebshare` | 爱你 | 520 / 0 | 未请求 | 0 | 非成功 HTTP，停止；历史通过不覆盖本轮失败 |

详细字节数、网络/休眠耗时、节点指纹和验证统计由部署环境的私有验收收据维护。原始响应、真实分享 URL、分享码、提取码、Cookie 和敏感头均未保留。

## 审核过的真实 DSL

当前 **1 条 production 规则、4 条 fixture_only 规则**。未达到本阶段期望的 2–3 条真实站点规则；其它公开候选未达到新增真实 DSL 的门槛，已通过且由标准 PanWebShare 覆盖的蜡笔原域保留原生适配器，不能为凑数提升等级。

| 名称 / 版本 | 适配器 / 固定 origin | 结构与证据 | 状态 |
| --- | --- | --- | --- |
| `huajuan_mx@1` | `dsl_html` / `https://www.huanjuanwp.shop` | 搜索 `div.module-card-item` 中独立标题锚点；按固定详情路径提取 ID；详情以 `span.mac_ulog_set[data-id]` 对齐请求，提取 `a.down-card-url` 全部公开链接；独立合成 fixture 与真实补测通过 | 可引用的源码内审核规则；默认关闭，身份/文件/播放未验 |

花卷脱敏 DOM 显示海报、更新提示和真正标题分处不同锚点。旧通用回退只看前 200 个锚点，并可能优先取海报更新提示，不能保证卡片标题和召回；本轮原生搜索已解析出 16 行，未复现历史的零行，不能把历史失败全部归因为一种 DOM。现已增加按容器提取标题的 HJ 回退，合成回归明确覆盖 205 个导航锚点、空海报和更新提示；真实规则直接固定卡片结构，不依赖该通用回退。详情 ID 来自静态 DOM，不读取内联脚本中的 ID。

配置只能引用源码白名单的 `name/version`，绑定精确审核 origin。配置和管理 API 不能注入规则正文、selector、headers、origins 或覆盖规则。fixture 规则只能在 `.invalid` 合成 snapshot 中测试，持久配置和管理 API 全部拒绝；API 仅返回 production 的 `name/version/adapter`，不暴露正文/摘要。生产 HTTP 路径与 canary 都禁止 Cookie/Authorization、重定向和夸克请求；原生 PanWebShare 即使在挑战页中见到有效卡片或分享，也在解析和索引更新前拒绝，不继续请求详情。public 响应仅允许 identity 编码、最多 2 MiB，避免预解压越界。DSL 多链接字段最多 30 个节点、16 KiB，超限报错；逐请求对齐详情，错 ID、交换 ID、重复 ID 均不产出候选。

模板：[spider-dsl-catalog.example.json](../../../examples/spider-dsl-catalog.example.json)，全部默认关闭。

## 静态淘汰与待覆盖的公开协议

只读取公开文档及 Go 文本作静态审查，未下载远程 Jar/JavaScript/Python，未执行远程代码。以下静态淘汰项没有额外发站点请求：

| 站点 | 公开证据 | 结论 |
| --- | --- | --- |
| 小酷盘 `xiaokupan.com` | [公开实现](https://github.com/fish2018/pansou/blob/main/plugin/xiaokupan/xiaokupan.go) 使用动态 `/_serverFn/{functionID}`、Seroval 载荷，失效后下载入口 JS 更新 ID 并重试 | 超出固定结构化 GET/JSONPath 边界，淘汰；不发起 canary |
| 盘搜 `www.pansearch.me` | [公开实现](https://github.com/fish2018/pansou/blob/main/plugin/pansearch/pansearch.go) 依赖动态 Next.js buildId，刷新接口并重试 | 本轮不接入，不下载站点 JS |
| 盘666 `pan666.net` | [公开实现](https://github.com/fish2018/pansou/blob/main/plugin/pan666/pan666.go) 为公开 Flarum GET，但讨论与帖子需要关系关联 | 当前单行 JSONPath DSL 不支持该 join，保留待覆盖；未 canary，不推荐 |

低频请求依据：[二小盘](https://github.com/fish2018/pansou/blob/main/plugin/erxiaopan/README.md)、[搜搜](https://github.com/fish2018/pansou/blob/main/plugin/sousou/json结构分析.md)、[云搜](https://github.com/fish2018/pansou/blob/main/plugin/yunsou/html结构分析.md)、[海搜](https://github.com/fish2018/pansou/blob/main/plugin/haisou/json结构分析.md)。搜搜只公开搜索 API，没有伪造详情 URL；海搜文档返回分享码和口令，当前未获得完整响应，不为它新增 URL 拼接规则。

## 本地目录与历史证据

只读核对当前本地 `xiaosa.json`：**115 项（109 个 type=3、6 个 type=1）**，其中 `csp_PanWebShare` 6 项（快映、木偶、闪电、多多、蜡笔、虎斑），`csp_PanWebShareHJ` 1 项花卷；`ext` 不作为可执行规则导入。八零是历史候选，不应根据历史记录声称仍在本快照中。HTTP 明文地址和带端口/IP 的备用地址不进入本轮 HTTPS canary。

原生模板 [spider-panwebshare-catalog.example.json](../../../examples/spider-panwebshare-catalog.example.json) 现有 **19 项（17 PanWebShare、2 HJ）**，全部关闭；含历史失败项与本轮 HTTPS 审查项，目录存在不等于推荐。标准 CMS 模板仍有 6 项且全部关闭。本机已有 Spider 节点的生产配置未被这些模板改写。

2026-12-03 one 历史结果仅保留为来源证据，不替代本轮验证：

- 六个 CMS：IKUN、暴风、量子各完成 20 行搜索与首条详情，但没有规范夸克候选；SDZY、快车、天涯返回 HTML 导致 JSON 协议失败。没有一个通过夸克候选门槛。
- PanWebShare：多多 `.cc`、`tv.214521.xyz`、蜡笔 `www.mmpanpan.site` 与花卷 shop 曾出现规范候选；本轮 `.cc` 失败、mmpanpan 本页零行，已在上表更新，不沿用“高可靠”结论。
- 多多 `.top` 403；木偶 `.site` 302、两个数字备用域断连、`.asia` 无安全详情路径；历史八零域 `.eu.org` 无安全路径、另外两个备用域 520；花卷原域连接重置后停止。没有跟随重定向或回退 HTTP。

## Phase D 推荐与门槛

本轮只有 **花卷 shop（优先 `huajuan_mx@1`）与蜡笔原域（原生 `panwebshare`）** 完成搜索和首条详情并产生规范候选，可进入 Phase D 的优先验收清单。它们仍未核验作品/年份/季集/版本/文件，不标 `quark_usable`，模板保持关闭；同一站点的备用域不能算独立召回证据，也不应同时凑节点数量。

3.6.5 部署后先以明确配置 diff、原有矩阵/HTTP/任务槽与 7.5 秒预算验证《爱你》《庆余年》：确认 Spider 在首批得到启动机会，单源高分不能把它直接 skipped；记录各节点状态、来源及候选数，不记录真实分享 URL。协议完整后再由监督者授权既有身份/文件核验及剧集、电影真 4K 前 5 秒解码，不能沿用本阶段零夸克请求的证据代替真实播放验收。完整 30 样本召回/精度/P50/P95 基准及更多真实 DSL 规则仍待完成。
