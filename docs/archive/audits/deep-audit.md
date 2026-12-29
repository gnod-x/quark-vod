# 夸克点播深度审计

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

后续开发修复与验收见[修复记录](deep-audit-fixes.md)。下文保留 2026-12-11 的审计事实，
不将源码修复等同于现役生产已切换。

2026-12-11，主审 + 三个专项 agent：搜源/作品身份、转存/播放保护、API/UI/凭据边界。
本次完成源码审查、运行态只读取证、隔离反例复现和跨组复核；没有修改应用代码、生产配置、任务计划或业务数据库，没有真实云写、删除、确认身份、恢复或重启。

对象是当前 `3.7.0-source-review-20261211`，基于 `9b3bb359` 加既有未提交修复。
源码与固定 worker 安装的 113 个 Python 文件一致；容器中审计涉及的 9 个模块另行核验。
不能用公开 3.7.0 的 CI 成绩替代这份本地源码的结论。

历史证据已完整校验归入当前故障槽的历史审计材料（仓库外：`/home/dong/.agent-context/verification/quark-vod-workbench/inventory-metadata-incident-latest/prior-resolved-audit/README.md`）。
其中只保留合成复现、脱敏运行摘要和测试记录，不包含生产凭据、私有分享链接或数据库副本。

## 结论与优先级

确认 11 项代码/配置协作问题：1 项 P1、9 项 P2、1 项 P3。P1 优先消除误删除路径；P2 按当前业务影响修复；P3 为并发性能优化。

| 编号 | 级别 | 问题 | 证据与实际影响边界 |
| --- | --- | --- | --- |
| F01 | P1 | HTTP 200 错误页被认成非视频，触发删除、清 intent、封源 | 真正 HTTP transport + 模拟云操作复现；未观察到生产误删 |
| F02 | P2 | 追更固定首批失败造成后续条目饥饿 | 21 条日历两轮复现；线上 297 条到期，最近 19 次自然追更全为 partial |
| F03 | P2 | 数字片名被当成上映年份，正确文件无法使用或确认 | 5 部真实片名的合成文件及真实 FastAPI 路由复现 |
| F04 | P2 | 自动择源漏检同名作品父目录的明确年份冲突 | 同一清单自动 matched、人工绑定却 conflict；未实际保存或验证画面 |
| F05 | P2 | 保鲜脚本重新启用已关闭的受管搜索源 | 隔离同步复现；线上花卷 HTML 与同域 Spider 同时启用 |
| F06 | P2 | 旧无年份记录被兼容查询命中后，最终播放又拒绝 | 临时 SQLite/STRM 完整 resolve 复现；现场未找到对应带年份映射的 done 行 |
| F07 | P2 | 已取消 OAuth 的旧轮询仍能覆盖新会话凭据 | 并发 barrier + 真实临时配置持久化复现；未观察生产覆盖 |
| F08 | P2 | 连接检测跨 origin 重定向转发授权头 | 本机两个 HTTP origin 验证；需已配置上游返回重定向，未观察真实凭据外泄 |
| F09 | P2 | 首启接受中文管理令牌后锁定，浏览器无法发送 | 首启/锁定和 HTTP 客户端编码已测；浏览器 ByteString 失败依据代码/标准，未跑真实浏览器 |
| F10 | P2 | 普通自动任务丢失安全的业务结果与失败原因 | 线上追更事件只有 starting/finished，error=null；源码吞异常并丢弃普通任务输出 |
| F11 | P3 | 不同影片的相同 Range 块被同一锁串行 | Event 控制的双影片并发复现；未证明现场卡顿由此造成 |

## 运行态事实

运行摘要取于 22:47，业务状态复核于 23:01，均为 Asia/Shanghai。

- API `/health` 为 200，版本 3.7.0；容器 healthy、未 OOM。唯一 worker active、心跳新鲜、`NRestarts=0`。SQLite schema 3、`quick_check=ok`。
- 不带令牌访问 `/stats`、自动任务和网盘管理均为 401；未找到可复现的管理鉴权绕过。
- 最近保留的 32 条自然任务记录：追更 19 partial；日更 2 interrupted、1 partial；RSS 7 complete；摘要 3 complete。两次 interrupted 标记 `worker_stopped`，不能将其直接归为代码故障。
- 321 条追更日历中 297 条到期。当前首批包含 1 条用户在看与 19 条较旧条目；后者到期日期从 2024 年开始，最近 22:00 的追更再次更新了它们。第 21 条及后续没有公平推进保证，不能断言其它任务也从未触达它们。
- 今日日更为 partial：待上架 checked=6、errors=6；TMDB 阶段 TimeoutExpired；分集 checked=20、errors=28；来源阶段仍有 unknown。canary 为 10/10 短读，不能替代完整播放验收，也不能推翻失败阶段。
- 搜索有 9 个启用节点；`huajuan_mx_dsl` 与 `huanjuan` 为同 origin。两个蜡笔节点及多多节点在当前进程保留的最近 5 次尝试中均为 0/5，错误分别为 HTTP 5xx、TLS、HTTP 520。PanSou 可达，15 插件中 11 活跃、4 失败。这是当时样本，不是所有作品的搜索成功率。
- 转存行 done=43、failed=22、cleaned=15。保留 11 个未决 save intent；清理队列有 9 项到期未清。未知提交和保护中的对象本来就应保留，不能据这些计数授权重提或删除。

## F01：错误成功响应触发破坏性判断

位置：[transfer.py:122](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L122)、[transfer.py:503](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L503)、[transfer.py:692](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L692)、[transfer.py:722](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L722)。

嗅探针对至少 50 MiB 的非标准视频后缀文件，候选筛选另有体积门槛。它读取前 64 字节，长度达到 16 且无法识别魔数时即抛 `ConfirmedNonVideo`；没有证明响应内容是精确原对象的文件头。HTTP 200 的 HTML/JSON 错误页也能到达该判断。

隔离复现使用 1 GiB 合成远端对象，唯一目录叶、fid 和大小全部通过；真正本机 HTTP 返回 200/text-html。`_resume_save` 随后调用模拟存储删除一次、清掉持久 intent、标记分享 dead，记录变成 failed。标准 `.mkv/.mp4` 跳过这段嗅探，不应扩大影响范围。

已专门证伪 HTTP 403/502：默认 urllib 会抛 HTTPError，这两种对照均删除 0 次、保留 intent、不封源。下载白名单与精确槽位检查分别证明地址和删谁，无法证明错误响应来自真实文件内容。

修复方向：将错误页、内容编码/区间异常和大小不一致归为未知并保留文件/intent；把可读性探测与允许删除的非媒体证据分开。不能仅放宽魔数列表或对 HTTP 200 默认信任。

复现：`transfer_playback/repro_nonvideo_error_page.py`；对照：`api_ui_security/repro_nonvideo_status_control.py`，分别设置 `AUDIT_STATUS=403/502`。两组 agent 与主审独立复核。

## F02：追更失败项占满固定批次

位置：[db.py:1100](../../../apps/server/src/quark_vod/infrastructure/database/db.py#L1100)、[vod_automation.py:373](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/vod_automation.py#L373)、同文件 407、414 行。

每轮只处理按 `is_user_watching DESC,next_air_date` 排序的前 20 条到期记录。partial 和 exception 不推进单独重试时间、游标或公平顺序；`updated_at` 不参与选择。保留失败重试是必要保护，但当前实现会反复选择相同失败批次。

用真实临时库创建 21 条日历，前 20 条模拟上游不可用，第 21 条可成功结束。连续两轮访问列表完全相同，第 21 条从未执行。源码交叉检查没有找到另一个保障追更公平性的轮换器；订阅或 `seed_calendar` 更新个别条目不能提供全表保证。

建议保留业务上的待处理状态，另设退避/检查游标和有界公平批次；不应把不完整条目标成成功，也不靠增大 limit 掩盖饥饿。

复现：`repro_ops.py` 的 `calendar_starvation`；线上证据：`operational-evidence.json`。

## F03、F04：年份身份判断同时存在误拒绝与漏拒绝

F03 位置：归档时的 `source_identity.py` 第 534 行 与 105 行。
对完整文件名先抽取全部 `19xx/20xx`，未扣除可信片名本身，导致《1917 (2019)》《2012 (2009)》《2001: A Space Odyssey (1968)》《请回答1988 (2015)》《1923 (2022)》的正确合成命名全为 `conflict/year`。精确人工绑定同样失败；《1917》查包路由返回零文件、零确认选项，确认预览也报 hard conflict。修复需先消费完整标题/别名，再提取独立上映年，并保持翻拍作品真正年份冲突的拒绝。

F04 位置：归档时的 `source_identity.py` 第 411 行 与 682 行。
父目录年份检查在 `if binding` 内。目标为 `目标电影 (2026)`，同名父目录标为 2025、basename 标为 2026时，无绑定自动结果 matched，相同清单增加人工绑定却 conflict/year；剧集也有同样不一致。只针对有作品身份语义的同名目录，不能将“2025年度合集”等容器年份全部当成冲突。

查包和云写前都经过同一个 selector；后续 `prepare_save` 只核 fid/name/size/parent，不补作品年份语义。该漏检与 `docs/source-identity.md`、`docs/share-profile.md` 的明确年份冲突契约不一致。已证明矛盾清单会被选择，未执行真实转存或证明已发生错片。

复现：`search_identity/repro_identity.py` 与 `identity-evidence.json`。两项均经另一个专项 agent 独立复跑，主审复核。

## F05：搜索源保鲜覆盖管理员停用状态

位置：宿主 sync_quark_search_sources.py:685（仓库外：`/home/dong/projects/hometheater/scripts/sync_quark_search_sources.py:685`）、734、747 行；调度入口为 `scripts/update_tv.sh:144/151`。

同步器用探测成功的域名重建受管 HTML 节点，固定 `enabled=True`，并整体替换原受管节点。隔离输入里 `huanjuan.enabled=False`，运行一次模拟成功探测后变为 true；非受管 Spider 保留。原节点的其它管理员定制字段也不在该重建文档中。

现场花卷 HTML 和同 origin Spider 同时启用，与历史部署中关闭重复 HTML 的策略不一致。公平队列按 provider 派发，因此可占不同首轮槽；早停按 node.id 计两节点证据，同域两 ID 可以满足当前条件。这是配置协作和来源多样性问题，不能独立宣称安全漏洞，也没有证明某个实际结果因此漏搜。

建议保鲜只维护明确归属的域名/活性字段，保留显式停用和用户配置，通过与管理端协调的锁/CAS 提交；需要重新启用时使用可见的明确操作。

复现：`repro_ops.py` 的 `search_sync_reenables_disabled_node`；现场同域关系：`runtime-sanitized.json`。

## F06：兼容查到旧片源，最终结果校验又拒绝

位置：[db.py:805](../../../apps/server/src/quark_vod/infrastructure/database/db.py#L805)、825 行，[server.py:230](architecture-round-3.md#旧入口对照)、693 行。

`library_title` 和 `find_done_transfer` 能从唯一 STRM 映射将无年份旧记录认成带年份作品；`resolve_playback` 也先恢复该身份。但 `_finish` 将请求与原始数据库 Work 严格比较，无年份与带年份 title 不等，故报 `transfer_result_changed`，正常播放返回不可用。

真实临时 SQLite/STRM、模拟远端仍存在的完整 `resolve_playback` 路径已复现；旧行继续 done，未联网。现场 19 条无年份 done 行中，未查到满足本反例的带年份 STRM 映射，因此不宣称当前 19 条都无法播放。

建议最终校验复用同一个可信身份归一化结果，仍核原 transfer ID、路径、版本、年份冲突；不能简单删除结果一致性门禁。

复现：`transfer_playback/repro_legacy_playback.py`。现有回归只测兼容查询命中，未走最终播放。

## F07：OAuth 取消不约束在途提交

位置：[quark_official_oauth.py:66](../../../apps/server/src/quark_vod/engine/drives/providers/quark_official_oauth.py#L66)、102 行，[runtime_settings.py:729](../../../apps/server/src/quark_vod/infrastructure/config/runtime_settings.py#L729)。

poll 取到 session 引用后释放锁进行网络调用；cancel 仅从字典移除。旧 poll 返回后不复核会话身份/取消/过期便持久保存凭据。保存虽然有文件锁和 revision，却没有预期会话或 token CAS。前端不同 sequenceKey 和迟到响应过滤只能抑制 UI 更新。

barrier 复现顺序为阻塞旧 poll、取消、完成新会话保存、释放旧 poll；旧凭据仍覆盖新凭据，revision 再次前进。真实写入的是临时 0600 配置，未用真实 OAuth 账号。

建议将会话身份/取消复核和保存放进同一提交边界，覆盖双 poll、过期、新会话和设置并发；单独增加一次写前检查仍有 TOCTOU。

复现：`api_ui_security/repro_oauth_cancel_race.py`，两个专项组和主审复核。

## F08：连接检测将凭据带至重定向目的地

位置：[runtime_settings.py:838](../../../apps/server/src/quark_vod/infrastructure/config/runtime_settings.py#L838)、871 行。

Jellyfin 和 AI 检测使用默认 `urllib.request.urlopen`，跨 scheme/host/port 的重定向没有限定 origin；Authorization 会随 302 带往其它 origin。本机两个端口的服务中，目标端确实收到两种合成授权头，任意 HTTP 200 的 `{}` 还被报为有效连接。

触发前提是管理员已配置的上游/反代返回重定向，例如误配、上游被控或 HTTP 链路被改写。管理鉴权限制谁能点检测，不能限制上游跳转。未观察到现役凭据外泄，也不是免鉴权直接窃密。

建议复用 OpenList 已有的拒绝重定向策略，或严格限定同 origin，并核验服务响应结构。`search_ai.py` 和包内 `integrations/hometheater/ai.py` 的同类 HTTP 调用也应统一复核。

复现：`api_ui_security/repro_connection_redirect_credentials.py`；真实回环 transport，只有假密钥。

## F09：首启字符集与 HTTP Header 不兼容

位置：[runtime_settings.py:418](../../../apps/server/src/quark_vod/infrastructure/config/runtime_settings.py#L418)、440 行，[ConnectScreen.tsx:54](../../../apps/admin/src/components/ConnectScreen.tsx#L54)、[http.ts:24](../../../apps/admin/src/core/http.ts#L24)。

前后端只按各自字符长度及空白规则校验，至少 16 个中文字符的令牌可被接受并写入。之后初始化永久锁定为 409，但前端用 `Headers.set` 写 Authorization，浏览器的 ByteString 不能携带大于 255 的字符，无法完成连接，需要宿主修复令牌来源。

合成 FastAPI 复现为初始化 200、needs_setup=false、重设 409；主审另直接核验真实保存和锁定，httpx 构造 Header 抛 UnicodeEncodeError。浏览器失败本轮只依据源码与标准，没有执行真实浏览器；不将 httpx 更严格的 ASCII 限制泛化到所有 Latin-1 字符。

建议前后端和令牌读取统一为明确 printable ASCII 字符集，在持久化前拒绝不兼容值。

复现：`api_ui_security/repro_unicode_admin_token.py`；主审结果：`unicode-direct-result.json`。

## F10：普通自动任务没有可定位的安全失败结果

位置：[vod_automation.py:414](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/vod_automation.py#L414)、[airing_chase.py:16](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/airing_chase.py#L16)、[automation_runner.py:548](../../../apps/server/src/quark_vod/workers/scheduler/automation_runner.py#L548)。

追更逐条 catch Exception 只累计 errors，不记录原因或安全作用域；最后 JSON 摘要写普通 stdout。runner 只接受 workbench_operation 的带前缀事件，其他 stdout/stderr 计数后丢弃。最终追更记录只是 partial、exit_code=1、error=null，事件只有 starting/finished，通知却提示去看调度日志。

丢弃可能含秘密的原始 stdout 是必要边界，问题是缺少与之配套的安全结果通道。与日更已有结构化阶段报告相比，普通追更无法区分 TMDB、分享读取、身份冲突、Jellyfin 或保护门禁，妨碍解释已持续出现的失败。

建议复用有界脱敏事件协议，为普通任务提供固定 error_code、计数和安全作用域；不恢复原始输出持久化，不打印 URL/凭据。

证据：`operational-evidence.json` 中真实最新追更事件；`repro_ops.py` 的两个相同失败汇总与源码行为一致。此项不推断 19 次 partial 的唯一底层错误原因。

## F11：跨影片 Range 锁造成无关阻塞

位置：[media_cache.py:70](../../../apps/server/src/quark_vod/infrastructure/cache/media_cache.py#L70)、73 行。

缓存键含 `(identity,skip,index)`，分段锁却只有 `index % 64`。两个影片都读第 0 块时，第二个必须等第一个读取完，即使 5 个上游槽仅用了一个。Event 控制的慢片/快片并发测试稳定复现，无网络或真实媒体。

建议使用完整缓存 key 派生锁或有界 per-key in-flight 合并，继续保留同块去重、预读限制和总读取槽位。影响需要不同影片并发读取相同块且缓存未命中，单路播放不受这类跨片阻塞影响，保守列 P3；尚未量化线上延迟，不把它当成已有卡顿的既定原因。

复现：`transfer_playback/repro_range_head_of_line.py`。

## 交叉质询与测试边界

各组先独立找反例，再读取其它组脚本和调用链。重要修正包括：误删除限定 HTTP 200 错误页，403/502 被对照排除；目录年份冲突只限身份相关同名目录；同域两节点满足当前节点 ID 契约，并不构成独立鉴权漏洞；原生盘根目录变化有后续 effective() 拒绝，不列跨盘删除缺陷。

现有定向回归共 12 模块、175 项通过：转存/恢复/换源/Range/播放 91，API/运行设置/OAuth 22，身份/API/综艺/搜索调度 62。通过意味着原有测试没有失败；以上新增反例说明这些边界未被覆盖。没有运行完整测试全集、真实云写/删除、全片/设备播放、公网访问或通知送达验收。

新增破坏性缺陷和凭据问题均使用临时状态与合成服务。真正云删除用 mock 记录调用，不能声称生产媒体已经丢失；冲突命名未解码，不能声称已发生实际错片。四个新增原生盘仍没有本轮真实账号写入/设备验收，不把它们默认关闭视作故障。

建议修复顺序：F01 → F02/F10 → F03/F04/F05 → F07/F08 → F06/F09 → F11。先消除误删除条件，再恢复可观测和公平追更，随后收紧身份及凭据状态机。每项分别补对应反例，并回归已有保护；本报告未执行修复或生产发布。

本轮独有报告与合成证据已归固定目录；临时任务按统一保留流程登记并回收。统一保留清理的候选、执行和既有告警以证据目录中的 `retention-summary.json` 为准，未知或受保护材料不删除。
