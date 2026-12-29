# 夸克点播部署后第二轮缺陷分析

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

分析日期：2026-12-12，Asia/Shanghai。对象为本机现役
`3.7.0-remaining-audit-20261212`，部署源码提交
`80be0367e689229420375b81c4a9145f5c1a6496`，SQLite schema 3、drive-runtime schema 2。

后续修复状态：N01–N10 已修复、推送 dev 并部署；最终行为与验收范围见
[第二轮修复记录](post-fix-audit-fixes-20261212.md)。下文保留分析当时的现役反例与观察。

本轮确认 10 组问题：3 组 P1、7 组 P2。P1 表示应优先修复的状态完整性、
误删或凭据风险，不表示已经发生生产事故。所有新缺陷均通过现役安装包的离线反例确认；
真实云端响应是否会满足特定故障条件，仍需另有运行证据。

当前源码已将下方脚本改为验证修复后的行为，提供 `--source` 入口。下文保留当时的反例与命令。

本轮仅分析，新增本文和[复现工具](../../audit_repros/post_fix_audit_20261212.py)，并在开发契约登记报告入口。
没有修改应用实现、生产配置、任务计划或业务数据，没有执行生产云写、删除、
身份确认、通知、服务重启或部署。危险行为使用合成对象和模拟后端，未访问真实凭据。

## 范围与证据

权威源码为 `quark-vod-workbench`，旧 `quark-vod` 运维 checkout 不作为当前实现来源。
本轮核对 `apps/server/src/quark_vod/main.py` 与 `apps/server/src/quark_vod/**/*.py` 共 115 个 Python 文件，
与现役 worker 固定发行中的安装包全部逐字节一致；未重新核对全部静态资源及镜像载荷。

现有 F01–F11 和 R01–R10 已部署，详见[上一轮修复记录](remaining-audit-fixes-20261212.md)。
本文使用新编号 N01–N10，避免把历史缺陷重新算作现役问题。特别是：

- N01 位于 Quark 原生枚举，不是已修复的 OpenList `list()` 完整性问题。
- N02 位于强制重置和换源回收，不是上一轮普通配额/到期清理问题的重复报告。
- 生产 `/api/admin/workbench/works?limit=1` 本轮返回 200、total=1666、returned=1，
  旧版超过 20,000 映射即拒绝的故障已消失。

生产只读快照采集约为 15:07–15:18：

| 项目 | 本轮观察 |
| --- | --- |
| API 容器 | running / healthy，OOMKilled=false，RestartCount=0 |
| 独立 worker | active / running，NRestarts=0，无正在执行的任务 |
| SQLite | `mode=ro` 正常读取 WAL，`quick_check=ok` |
| 转存记录 | done=35、failed=22、cleaned=23 |
| 播放映射 | 20,907 条 |
| 未决保存 intent | 11 条，均缺 task ID；保留是保护行为，不能自动清空 |
| 作品季规模 | 1,199 季；说明 N08 的 500 季边界值得关注 |
| 旧行与后继 | 4 条非当前记录存在同作品 done 后继；未在生产触发 N05 |
| 追更日历 | 324 条，其中 303 条到期；不能据此归因 N07 |

当前发行约 13:49 启动。05:00 日更、12:30 追更的 partial 都开始于切换之前，
不能作为当前版本失败收据。15:00 RSS 在当前版本 complete，但该收据不能代表所有业务链路通过。
现网日历快照未发现 Ended 或“最高季尚未来临”的记录，因此 N07 没有具体生产漏集收据。

## 问题列表

| 编号 | 级别 | 缺陷 | 可见影响 |
| --- | --- | --- | --- |
| N01 | P1 | 原生目录异常响应、重复页被当成完整枚举 | 有效转存被标 cleaned、live 入口退回 pending |
| N02 | P1 | 强制重置/换源回收未充分复核对象身份 | 条件满足时删除同名目录或已被替换的对象 |
| N03 | P1 | Quark Cookie 请求跟随跨域和降级重定向 | 不安全 Location 可携带登录 Cookie 到其它主机 |
| N04 | P2 | 更新/清空 Cookie 不废弃滚动账号缓存 | 保存新登录，检测和实际请求仍使用旧登录 |
| N05 | P2 | 重置历史行改写当前片源共用入口和审计 | 新行仍 done，入口却变 pending，来源审计被清空 |
| N06 | P2 | 强制重置遗漏置顶/近期访问保护 | 页面承诺核对保护，实际仍允许删除 |
| N07 | P2 | 完结或登记下一季即停止当前季追更 | 最后几集或本季缺集尚未补齐，日历就退出 |
| N08 | P2 | 日历回填固定检查排序前 500 季 | 重复分批不能推进到第 501 季之后 |
| N09 | P2 | 就绪总预算未传递给目录刷新 | 慢后端超时远超预期，占用解析线程 |
| N10 | P2 | 后端切换不更新媒体缓存身份 | 同一路径可能混用旧、新后端字节 |

## N01：异常目录响应被解释为权威缺失

位置：[quark_drive.py:322](../../../apps/server/src/quark_vod/engine/drives/providers/quark_drive.py#L322)、
[quark_drive.py:377](../../../apps/server/src/quark_vod/engine/drives/providers/quark_drive.py#L377)、
[quark_drive.py:430](../../../apps/server/src/quark_vod/engine/drives/providers/quark_drive.py#L430)、
[selfheal.py:49](../../../apps/server/src/quark_vod/workers/maintenance/selfheal.py#L49)、
[selfheal.py:167](../../../apps/server/src/quark_vod/workers/maintenance/selfheal.py#L167)。

`_quark_list_fid()` 对 `data`、`list` 使用 `or {}` / `or []`，没有严格校验必需字段，
并将 total 直接转整数。`code=0, data=null`、空 data、负 total 都可变成正常空目录。
完整性检查还未识别跨页重复 FID、总数变化等情况；分享枚举 `_share_page_all()` 有同类缺口。

隔离实测：上述三种异常均使 `remote_exists()` 返回 False，自愈也判定文件缺失。
进一步运行真实 SQLite、STRM 和 `_restore_missing_batch()`，只模拟云端响应：
原本有效的 done 行变 cleaned，live STRM 变 pending，统计为 restored=1、failed=0。
另一反例每页重复同样 100 个对象、total=200，原生目录和分享目录均返回 200 条，
实际上只有 100 个唯一 FID，却被当成完整枚举成功。

影响是故障响应能够触发持久状态变更，可能迫使下一次播放重新查源或恢复。
没有实际删除云对象的收据，也不能断言一定会重复云保存。
[播放解析路径，原 server.py 第 310 行](architecture-round-3.md#旧入口对照)同样依赖权威存在性，具有相同入口风险。

修复方向：严格验证响应结构、合法 total、分页总数一致性、对象字段及去重，
只有完整快照才能证明缺失。损坏、截断、重复或身份不明一律保留为 unknown，
不得通过空列表进入清理。验收需覆盖“异常响应后 DB 和 live STRM 完全不变”。

## N02：删除前没有证明仍是原对象

位置：[main.py:936](../../../apps/server/src/quark_vod/main.py#L936)、
[replacement.py:123](../../../apps/server/src/quark_vod/engine/transfer/replacement.py#L123)、
[transfer.py:73](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L73)、
[quark_drive.py:542](../../../apps/server/src/quark_vod/engine/drives/providers/quark_drive.py#L542)、
[openlist_client.py:233](../../../apps/server/src/quark_vod/integrations/openlist/openlist_client.py#L233)。

强制重置检查路径位于 `vod_…/leaf`、未被其它记录引用、保存任务终态和入口恢复，
随后直接按路径删除；没有枚举核实目标仍为原视频文件，更没有比较大小或目标稳定身份。
OpenList `/api/fs/remove` 的名字参数既可删除文件，也可删除目录。

隔离实测包含两层：强制重置调用 delete 一次、list 零次；再使用真实
`delete_remote → QuarkDrive.remove → OpenListStore → OpenListClient.remove` 调用链，
仅模拟后端删除协议。原 `displaced.mkv` 被替换成含未知子文件的同名目录后，
该删除请求仍被接受，合成后端中的未知子文件随目录被删除，数据库标 cleaned。

换源回收会枚举，但 `_retire_old()` 只比较名字和“非目录”。旧记录 size=100，
当前同名对象 size=999、FID 为另一对象时，依旧删除并清理旧行。
这条反例运行在独立模式；集成模式的新入口检查也未补上旧对象身份比较。

触发需原位置对象已被替换等条件，本轮没有操作生产云端。
强制重置反例明确模拟了“外部保护核验允许维护”，不证明可以绕过真实正在播放门禁。

修复方向：各删除入口共用精确对象核验；类型、名称、大小以及可用的持久目标 FID/owner
必须相符，未知或改变则停止。`save_file_fid` 是保存源身份，不能未经证明当成云端目标 FID。
目录不能因为名字具有视频后缀就取得整目录删除权；如需清目录，必须完整证明所有后代归属。

## N03：登录 Cookie 随不安全重定向外发

位置：[quark_drive.py:83](../../../apps/server/src/quark_vod/engine/drives/providers/quark_drive.py#L83)。

`_request()` 手动添加 Cookie，然后直接调用默认 `urllib.request.urlopen()`。
标准重定向处理器允许跨主机及 HTTPS→HTTP，并将此处手动添加的 Cookie 带到下一跳。
现有 `api_http` 和 OpenList 的禁止重定向策略没有覆盖这条原生 Quark 请求链。

隔离实测保留标准重定向处理器，仅用内存 handler 代替 HTTP/HTTPS 通信：

```text
POST https://drive.quark.cn/...    Cookie present
302 Location: http://synthetic-sink.invalid/redirected
GET  http://synthetic-sink.invalid/redirected    Cookie still present
```

没有 socket、DNS 或真实 Cookie。触发前提是上游或所用代理返回此类 Location；
本轮未发现真实夸克返回恶意跳转，不能描述为已泄露。
该反例只确认 Cookie 客户端，不扩大为所有官方 OAuth 客户端都已验证有同一漏洞。

修复方向：网盘控制 API 默认拒绝重定向。确需跳转时逐跳校验固定 HTTPS origin，
禁止降级及凭据跨 origin，云写不得因重定向自动改方法或重提。

## N04：显式 Cookie 变更被滚动缓存覆盖

位置：quark_accounts.py:61（历史路径：`apps/server/src/quark_vod/application/devices/quark_accounts.py#L61`）、
quark_accounts.py:72（历史路径：`apps/server/src/quark_vod/application/devices/quark_accounts.py#L72`）、
[quark_drive.py:38](../../../apps/server/src/quark_vod/engine/drives/providers/quark_drive.py#L38)、
[config.py:321](../../../apps/server/src/quark_vod/infrastructure/config/config.py#L321)、
[main.py:801](../../../apps/server/src/quark_vod/main.py#L801)。

一旦响应中的 Set-Cookie 更新过账号，`AccountPool.main(original)` 就无条件优先返回
`cookies['main']`，不检查显式来源是否已经改变。Cookie API 只清 transfer 缓存，
不作废账号池、关联 token 或其持久滚动状态。

隔离实测：底层配置已读取新 Cookie，驱动仍取旧 Cookie；随后显式来源为空，
驱动仍非空。检测走同一账号池，因此可能将旧登录的检测结果显示为新配置有效。
若设置了 Cookie state file，源码还允许旧状态跨重启恢复；此延伸未用生产私密文件验证。

修复方向：显式凭据变更要产生新的账号代次，原滚动状态和 token 绑定不能跨代次继承。
API 与 worker 应同时识别新来源；迟到旧响应的滚动更新不得覆盖新登录。
验收覆盖替换、清除、恢复持久池和更新中的在途请求。

## N05：重置旧行会破坏新片源的共用入口

位置：[main.py:875](../../../apps/server/src/quark_vod/main.py#L875)、[main.py:955](../../../apps/server/src/quark_vod/main.py#L955)。

重置按作品、季集和 variant 查 STRM，直接恢复 pending，随后按同一作品键清来源审计。
它没有证明入口仍指向被重置的 transfer，也没有检查是否有后继 done 行。
强制重置分支也沿用这套共用映射操作。

隔离实测分别对旧 done 行及旧 cleaned 行执行普通重置：入口原本指向新行的 remote，
请求仍成功；新行继续 done，但共用 STRM 变 pending，刚保存的来源审计被删除。
本轮生产快照存在 4 条“非当前记录 + 同作品 done 后继”，但没有在生产尝试触发。

这会造成入口回退及审计丢失，不等于新云对象被删除，也不等于永久不可播放；
后续 resolver 可能再次激活有效源。修复应绑定当前 transfer/remote 和活动来源版本，
对历史行只变更其自身状态；清审计也需证明它属于该旧行，不能按作品键无条件删除。

## N06：强制重置没有执行页面承诺的保护检查

位置：[main.py:936](../../../apps/server/src/quark_vod/main.py#L936)、
[coordination.py:100](../../../apps/server/src/quark_vod/infrastructure/database/coordination.py#L100)、
[TransfersPage.tsx:138](../../../apps/admin/src/pages/tasks/TransfersPage.tsx#L138)。

页面写明“服务端会核对播放与保护状态”，保护条目也显示“已受保护，服务端可能拒绝”。
但强制重置没有查询置顶、近期访问或完整观看/收藏保护集。
外层 maintenance 只确认维护开关、集成可用与当前播放会话，不等于上述条目级保护。

隔离实测：建立手动 pin 与近期访问记录，外部会话门禁模拟为允许维护后，
pin=true、recent=true 的记录仍接受强制重置并调用删除一次。
这不证明当前正在播放也能绕过，会话保护仍存在。

“强制”是否要显式覆盖某类保护可以另定义，但当前 UI 和契约没有给出该豁免。
修复应复用统一保护核验，未知时停止；如产品允许覆盖，必须具体列出将覆盖的保护，
由独立明确授权承载，不能沿用当前“会核对保护”的确认文案。

## N07：追更在补齐前就把当前季退休

位置：[vod_automation.py:388](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/vod_automation.py#L388)。

`airing_chase()` 在 `publish_staged()` 之前判断：TMDB 为 Ended/Canceled，
或 seasons 最大季号不等于当前行季号，就把当前季 `next_air_date` 写为 `9999-12-31`。
这两个条件都不能证明当前季已播集数已上架完整。

隔离实测分别模拟完结剧、当前季尚在播但下一季登记为 2099-01-01：
两者 publish_calls=0、retired=true、errors=0。
结果是当前追更日历失去重试，且统计看起来没有错误。

影响限定于该日历路径；其它 staging 轮询可能继续工作，不能说所有补集路径永久停止。
修复应先按当前季的已播清单核验本地缺集并补齐，未完成则保持可重试；
未来季的登记与当前季结束分开管理。验收覆盖完结当天、延迟出源及提前登记下一季。

## N08：500 季上限让回填长期检查不到后面的作品

位置：[workbench_calendar.py:88](../../../apps/server/src/quark_vod/application/library/workbench_calendar.py#L88)。

每次从 `sorted(grouped)` 开始，检查计数先增加，再判断日历是否已有该季。
已经存在、无需新增的前 500 季也会耗尽预算；没有 cursor、轮换或 offset，
因此“请分次处理”提示无法让后续运行向前推进。

隔离实测 501 季，其中前 500 季都有日历，只有第 501 季缺失：
检查 500 项，未访问第 501 项，API 调用为 0，executable=false，并提示分次处理。
同一数据再次调用会沿同样排序停在同一点。
现网有 1,199 季，具备规模条件，但本轮未证明具体哪部漏行位于排序后段。

修复应将“单次核验预算”与“全库扫描进度”分开，使用稳定游标/分段，
或先排除已存在项再有界核验。不能仅把 500 无限调高。验收必须实际连续执行多批并到达尾部。

## N09：13 秒就绪预算不约束慢刷新

位置：[server.py:137](architecture-round-3.md#旧入口对照)、
[openlist_client.py:179](../../../apps/server/src/quark_vod/integrations/openlist/openlist_client.py#L179)。

`_wait_direct_url_ready()` 创建 deadline，但先同步调用 `refresh_playback()` / `refresh_path_tree()`，
没有传递剩余预算。OpenList 逐级目录刷新可执行多个默认 60 秒请求及分页。
等刷新返回才计算 probe timeout，并且即使 deadline 已过仍至少给 probe 0.1 秒。

缩时隔离实测：总预算 20 ms，刷新等待 150 ms，实际约 154 ms，最后仍返回 ready=true。
该结果证明总预算不成立；没有让生产真实阻塞几分钟。
解析执行池只有 4 个 worker，慢刷新可长期占用线程，使排队播放解析进一步变慢。

修复应把同一个绝对 deadline 传到每层刷新、分页与探针；到期立即结束，
后台刷新也必须有界，不能只让调用方超时后任由线程继续积压。

## N10：切换 OpenList 后端仍复用旧媒体字节

位置：[media_cache.py:24](../../../apps/server/src/quark_vod/infrastructure/cache/media_cache.py#L24)、
[media_cache.py:94](../../../apps/server/src/quark_vod/infrastructure/cache/media_cache.py#L94)、
[server.py:102](architecture-round-3.md#旧入口对照)、
[runtime_settings.py:732](../../../apps/server/src/quark_vod/infrastructure/config/runtime_settings.py#L732)。

缓存版本包含 pan_type、transfer ID、remote_path、file_size 和 drive fingerprint，
不含 OpenList 配置代次。运行设置保存调用 `reset_clients()`，只清客户端与就绪结果，
没有清字节缓存；块键也不含来源 URL。

隔离实测使用相同文件记录、32 字节长度和 16 字节块：旧后端返回 A，首块进入缓存；
改为新后端并调用真实 reset 后，version 不变，首块仍取旧 AAAA，
未缓存的后半块则从新后端取 BBBB。反例使用局部 RangeCache，其键和读取逻辑与生产全局实例相同；
没有经生产设置 API 更换后端。

触发需要后端或映射变化后，同路径对应的内容身份也发生变化。
默认缓存 TTL 为 300 秒，因此可能在窗口内混合字节，引发花屏、解码错误或 seek 异常；
未证明生产跨账号泄露。简单换签名但内容相同不构成内容混合。

修复应把可信后端/映射代次加入媒体版本和缓存键，并阻止在途旧读取重新填入新代次。
验收覆盖配置切换前后的冷热块、旧 URL 拒绝和旧预取完成后的缓存隔离。

## 验证结果与重放

本轮运行 8 个已有回归模块，共 126 项，全部通过，无跳过：

| 模块 | 测试数 | 结果 |
| --- | --- | --- |
| `test_remaining_audit_fixes.py` | 19 | OK，显式安装包模式 |
| `test_transfer_evolution.py` | 22 | OK |
| `test_source_replacement.py` | 23 | OK |
| `test_admin_reset_intent.py` | 13 | OK |
| `test_media_cache.py` | 10 | OK |
| `test_drives.py` | 9 | OK |
| `test_workbench_calendar.py` | 24 | OK |
| `test_db_lifecycle.py` | 6 | OK |

其余模块使用仓库源码；源码已与现役安装包核对一致。测试在各自隔离目录执行，
未使用生产数据。通过只说明既有覆盖未发现回归，不能否定本文新反例。
本轮未重复执行历史的 1,460 项全量回归或前端构建，也未做终端整片解码与 seek 验收。

归仓复现工具使用现役固定发行 Python，19 个带断言的反例全部符合上述观察，
退出码 0，最终 `fixture_removed=true`。它们是缺陷反例，断言的是当前错误行为；
修复后对应反例应不再成立，再转为断言正确行为的正式回归。

重放时先登记独立任务目录，以工具返回的 path 作为 `--work-dir`：

```bash
python3 -B /home/dong/.agent-context/skills/homelab-ops/scripts/maintain_ai_artifacts.py \
  begin-task --project quark-vod-workbench --name post-fix-repro --pid "$$"

# 用上一步输出的独立目录替换 <registered-task-dir>；从仓库外运行，不设置仓库 PYTHONPATH。
/home/dong/releases/quark-vod/3.7.0-remaining-audit-20261212/venv/bin/python -B \
  /home/dong/projects/quark-vod-workbench/docs/audit_repros/post_fix_audit_20261212.py \
  --work-dir <registered-task-dir>
```

脚本清除业务环境配置，所有 SQLite、STRM 与账号文件均落入独立临时 fixture；
禁止 socket 连接，凭据为合成值，结束自动移除 fixture。
重放完成仍需按统一保留规则登记任务完成并回收空任务目录。

建议先修 N01、N02、N03，再处理 N04–N06 的账号与活动来源一致性，
随后修追更、回填、超时和缓存。共同原因是“无法确认”仍被当成可操作状态，
以及路径/作品键被当成足够的对象身份；应以统一核验和明确代次收束各入口。
