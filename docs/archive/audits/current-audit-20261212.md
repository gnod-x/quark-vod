# 现役夸克点播剩余问题分析

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

后续修复记录：[R01–R10 实现与验证状态](remaining-audit-fixes-20261212.md)。该记录对应未发布开发工作树，
不改变本文所记录的分析时点，也不表示现役服务已切换。

分析时间：2026-12-12 06:45–07:10，Asia/Shanghai。
对象：本机现役 `3.7.0-audit-final-20261212`，应用源码提交
`012f403e4b4a6cf18bab94057040f11a1696d10d`。

本轮读取正式源码、宿主契约、生产只读接口和 WAL-aware SQLite，并直接用固定发行的
Python 安装包运行隔离反例。没有修改应用实现、生产配置、任务计划或业务数据，
没有真实云写、删除、身份确认、恢复、通知或服务重启。
本文件及配套复现工具是分析成果，不是修复或部署收据。

## 结论与依据

确认十项当前实现问题：一项 P1 条件性误删风险，九项 P2 业务或核验缺陷。
其中工作台容量故障已通过真实生产 HTTP 请求复现；其余反例使用临时状态和合成上游，
不能据此宣称生产已误删或发生了某次并发覆盖。

此前 F01–F11 已随当前发行修复部署，不能重复当作仍未修复的问题。
本轮 R09 是播放就绪和 canary 的判断不足，不是旧 F01 的非视频删除分支回归。
R10 是日更调用链仍缺少任务事件，不能推断新版独立追更包装器也没有事件。

| 编号 | 级别 | 当前问题 | 核验方式 |
| --- | --- | --- | --- |
| R01 | P1 | 配额治理可连带删除同目录未登记对象 | 真实枚举/治理/STRM 恢复逻辑，模拟云删除 |
| R02 | P2 | 片库超过 20,000 条映射，整套作品范围读取拒绝 | 生产接口 409；当前 20,907 条 |
| R03 | P2 | 上架、播放、转存使用不同作品锁，可覆盖新激活入口 | 同步屏障并发反例，真实本地 STRM 写入 |
| R04 | P2 | 暂停任务的真实手动执行入队后被子进程拒绝 | 真实 runner、launch gate 和独立子进程 |
| R05 | P2 | 清理返回失败计数，日更仍标 complete | 模拟两次删除失败，真实汇总逻辑 |
| R06 | P2 | 幽灵条目治理与占位 URL 参数不一致 | 正式生成器与治理函数往返 |
| R07 | P2 | 原有 pending 重写也计为新增，统计与刷新失真 | 同一作品连续发布两次，只有一个文件 |
| R08 | P2 | OpenList 目录缺字段/未列全仍返回正常列表 | 合成响应通过正式客户端 |
| R09 | P2 | 错误页可通过就绪探针和 canary | 合成 HTTP 200 错误页，无真实媒体读取 |
| R10 | P2 | 日更阶段结果没有进入任务中心事件 | 当前自然任务文件与源码调用链 |

## 生产运行快照

- 容器 running/healthy，`OOMKilled=false`、`RestartCount=0`。
  镜像为 `sha256:251780b6912baea85e8e9d27354b29a610d05bc6dd2021bab0a188a7d6d95b52`，
  与部署契约一致；独立 worker active/running、`NRestarts=0`，心跳新鲜。
- worker 当时约 178 MiB，峰值约 359 MiB；这不能证明所有负载下资源都足够。
- `/health` 为 200/3.7.0，SQLite `quick_check=ok`。
  正式工作树与 worker 安装目录核对的 114 个 Python 文件逐字节一致。
  本轮没有重新核对全部前端、镜像及发行载荷文件。
- transfers：done=35、failed=22、cleaned=23；11 个未决保存意图均没有 task ID，
  距提交约 8.5–16.6 天。未知意图保留是保护行为，不能把它们清空或自动重提。
- `strm_map` 为 20,907 条、约 1,666 个作品/版本分组；
  追更日历 324 条，其中 303 条到期；待上架 410 条，其中当时到期 35 条。
- 发布后仅有 03:00 RSS 与 05:00 日更两条自然任务收据；RSS complete，日更 partial。
  保留窗口中的 18 次追更 partial 均开始于本次部署之前，不能作为新版自然追更失败的证据。

05:00 日更执行约 84 分钟，报告包括：

| 阶段 | 结果 |
| --- | --- |
| 待上架 | checked=20、published=10、errors=20，unconfirmed |
| TMDB | `TimeoutExpired`；阶段子进程预算为 3,600 秒 |
| 分集追更 | checked=20、added=161、errors=20；resource_busy=8、source_incomplete=12 |
| 幽灵条目 | checked=20、protected=20、retired=0 |
| 来源审核 | 30 部中 23 部 no_source、6 部 4K、1 部 HD，errors=0 |
| canary | 10/10 短读；受 R09 的核验强度限制 |
| 清理 | expiry=(8,0,4)，其中失败计数为 0；不能据 R05 认定本次实际发生清理失败 |

`added=161` 受 R07 影响，不等于新增了 161 个此前不存在的剧集文件；
`protected=20` 受 R06 影响，不等于证明了 20 部都在观看或收藏中。
来源审核的 no_source 仅限该轮已配置节点和目标，不是全网无源证明。

## R01：配额治理的删除范围大于已证明归属范围

位置：[cleanup.py:385](../../../apps/server/src/quark_vod/workers/cleanup/cleanup.py#L385)、
[cleanup.py:475](../../../apps/server/src/quark_vod/workers/cleanup/cleanup.py#L475)。

治理先完整统计顶层目录大小，再按目录前缀匹配 done 记录。
目录里存在至少一条匹配记录，且已登记的对象通过保护及 STRM 恢复后，
就对整个顶层目录执行 `ol.remove(remote)`。
统计只保留目录总大小和文件数，没有证明每个后代文件都属于这些记录。
未登记文件既不会进入保护核验，也不会进入恢复列表。

隔离反例：400 GiB 点播空间，其中一个冷目录有已登记的 80 GiB 视频和未登记的
20 GiB 私人文件；另有 300 GiB 不相关目录。模拟账号用量触发正常配额条件。
正式枚举、引用检查、STRM 恢复和状态提交均运行，只有云端删除及外部保护数据被模拟。
结果删除整个 100 GiB 目录、原登记行变为 cleaned，未登记对象没有单独核验。

这是需要满足配额、冷数据和目录混有未知文件等条件的风险，不是生产误删证据。
修复应以精确文件身份和完整目录归属为门禁；目录内有未知对象时保留目录，
不要仅凭路径名或“目录中有一条已登记记录”取得整目录删除权。
验收需覆盖未知兄弟文件、未知子目录、重复名称、未决意图及枚举不完整。

## R02：安全上限变成整个工作台的停用开关

位置：[workbench_library.py:19](../../../apps/server/src/quark_vod/application/library/workbench_library.py#L19)、
[workbench_library.py:129](../../../apps/server/src/quark_vod/application/library/workbench_library.py#L129)。

`rows()` 总是先读取最多 20,001 条全库映射，超过 20,000 就抛 409；
搜索过滤和 `limit=1` 都在这之后，不能降低读取范围。
`resolve(key)` 同样依赖这份全库读取，已知作品 key 也不能绕开。

生产真实请求 `/api/admin/workbench/works?limit=1` 返回：

```json
{"error":"workbench_library_limit"}
```

因此增强维护页不能查选作品；依赖同一读取的作品详情、范围预检、日历回填也受阻。
影视发现、既有 `/play` 和全部管理功能不因此一律失效，不能扩大故障范围。

修复应将作品筛选、分组、分页和 key 查询下推到数据库，分别约束单次结果与操作范围。
不能靠删片库记录，或单纯不断调高全表扫描阈值解决。
验收应使用超过现网规模的库，验证搜索一部作品及精确 key 仍可用，
同时保留每作品/每操作的数量与路径保护。

## R03：锁名不一致允许 pending 覆盖刚激活的播放入口

位置：[server.py:302](architecture-round-3.md#旧入口对照)、
[transfer.py:336](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L336)、
[tmdb_populate.py:605](../../../apps/server/src/quark_vod/integrations/hometheater/tmdb_populate.py#L605)。

三个入口的 `work:` 锁分别使用：

```text
播放协调：(cat, title, season, variant)
转存/换源：(cat, title, season, episode, variant)
上架占位：(cat, title, season)
```

它们哈希成不同文件，彼此不互斥；共享 library lease 也允许同时执行。
占位写入先读文件确认 pending，再进行原子替换，期间没有文件内容 CAS。

并发反例保持播放协调锁和精确转存锁：上架线程读取旧 pending 后暂停，
播放侧将同一路径写为 live `/play`，再释放上架线程。最终文件又变回 pending，
没有异常。原子替换只能避免半文件，不能避免覆盖更新。

修复应统一季/作品锁的构造与获取顺序，并在写入时核对原内容或文件版本。
不能简单把所有锁改为同一个不可重入锁而引入嵌套死锁。
本反例证明本地入口回退；没有证明发生重复云保存，精确文件锁和 intent 仍有保护作用。

## R04：手动执行语义只传到父进程

位置：[automation_runner.py:505](../../../apps/server/src/quark_vod/workers/scheduler/automation_runner.py#L505)、
[execute.py:55](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/execute.py#L55)。

父进程接受 `manual_run=true`，允许暂停任务真实运行一次；
子进程 `execute.main()` 重新读取 enabled，不检查这次合法手动执行的身份，
因此返回 1，未调用实际任务。

使用默认暂停的 digest，通过真实 enqueue、run_next、launch gate 和独立 Python 子进程：
queued 被接受，最终 partial/exit_code=1，计划未改变，事件仍为 starting/finished、error=null。
现有暂停任务测试走 dry_run；事件测试替换了 Popen，均未覆盖真实分发门禁。

修复应让子进程在现有持久运行身份核验后识别本次 manual_run，
同时保留退役任务拒绝、固定任务 ID 与业务保护开关；不能临时打开计划作为补救。
验收须真实启动子进程，并对演练、暂停任务单次执行、普通禁用拒绝和退役任务分别断言。

## R05：清理失败不能传到日更阶段状态

位置：[daily_update_and_prune.py:805](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/daily_update_and_prune.py#L805)、
[同文件:832](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/daily_update_and_prune.py#L832)。

`run_cleanup()` 返回 `(成功数,失败数,跳过数)`，没有异常也可能有失败。
日更包装器不检查第二项，始终返回 `complete=true`；外层阶段又只看 `errors`，
因此两次删除失败仍会把 cleanup 阶段记成 complete。
配额函数实际返回 tuple，包装器检查 `dict['blocked']` 的分支也无法表达现有返回值。

隔离复现输入 expiry=(0,2,0)，正式包装器返回 complete=true。
当前自然任务的 expiry 失败数为 0，本轮不宣称现网已经误报两次删除成功。

修复应统一阶段结果类型，明确 complete/partial/deferred 及错误数量；
保护导致跳过与删除失败分别处理，不能都视为成功，也不能自动解除保护。

## R06：正常占位文件永远过不了幽灵条目身份检查

位置：[vod_automation.py:312](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/vod_automation.py#L312)、
[tmdb_populate.py:592](../../../apps/server/src/quark_vod/integrations/hometheater/tmdb_populate.py#L592)。

生成器及恢复入口使用 `cat/t/s/e`；幽灵治理却读取 `cat/title/season/episode`。
由本程序生成的标准 pending 文件缺少 `title`，立即计为 protected，
连只读来源证据检查都不会执行。若只修标题字段，季集还会被默认为 0/0。

正式生成器输出与治理函数往返已复现：retired=0，source_checks=0。
当前日更 protected=20 与该路径相容，不能把它当作真实收藏/观看保护的证据。

修复应复用已有 `strm_manager.parse_pending_params` 并严格核对路径、作品、季集、版本；
对无法识别的入口保留 unknown 诊断，不伪装成已完成保护核验。

## R07：新增数统计的是写入动作，且包括无变化重写

位置：[tmdb_populate.py:581](../../../apps/server/src/quark_vod/integrations/hometheater/tmdb_populate.py#L581)、
[vod_automation.py:229](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/vod_automation.py#L229)。

已有 pending 只要符合入口格式，就再次原子写相同内容并返回 true；
`publish_staged` 将 true 累加为 published。相同电影两次发布都返回 published=1，
磁盘只有一个对应 STRM。剧集的 added 使用同一返回值，随后可能触发入库通知和整剧刷新。

实际日更 added=161 不能直接解释成新增 161 集；本轮没有逐文件追溯其真实增量。
这也会放大重复刷新、文件 mtime 变化及上游不完整时的重复工作，
但不能据此把当前 resource_busy 全部归因于此。

修复应区分 created/changed/unchanged，幂等文件返回 unchanged，
新增计数、通知与后续刷新依据真实变化；回归应重复执行完整发布路径。

## R08：OpenList 返回了多少条，不等于已经完整列出

位置：[openlist_client.py:117](../../../apps/server/src/quark_vod/integrations/openlist/openlist_client.py#L117)、
[cleanup.py:144](../../../apps/server/src/quark_vod/workers/cleanup/cleanup.py#L144)。

列表客户端直接执行 `(data or {}).get('content') or []`，不核对必需结构、
total 或分页完整性。`data=null`、`total=3` 但缺 content 都返回空列表；
total=2 而 content 只有一条也返回正常列表。
配额枚举只能验证已经返回的条目格式，无法获知被客户端丢失的完整性信息。

这会让统计低估或将缺字段看作空目录；不是当前云端响应确实被截断的证据。
原生夸克列表已有分页完整性检查，不能把本问题扩大成所有列表接口都不安全。

修复应严格验证结构与计数，必要时有界翻页；无法确认列全时抛出明确未知错误，
尤其不能让这份结果授权整目录删除。验收须覆盖空目录、截断、分页、重复与异常字段。

## R09：媒体就绪和 canary 对错误响应的判断不一致

位置：[server.py:137](architecture-round-3.md#旧入口对照)、
[daily_update_and_prune.py:765](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/daily_update_and_prune.py#L765)。

播放探针接受 200/206 加任意非空 body，仅排除两种 Content-Type，
未核实 Range、长度、编码或内容是否像错误页；
canary 更宽，只要 200/206 且有字节就计 readable，连 text/html 也接受。

隔离合成响应为 HTTP200 `<html>upstream unavailable</html>`：
标成 text/plain 时通过播放 readiness；标成 text/html 仍通过 canary 1/1。
旧 F01 已限制删除证据，不会因为本反例自动触发旧删除行为。

修复应复用一致的有界媒体探针：验证范围、对象大小、内容编码和已知错误载荷，
未知格式保留 unknown；不能将无法识别的容器直接当成非视频删除。
当前 10/10 canary 只证明当时响应有字节，不能证明它们已经解码成功或设备可播。

## R10：任务中心没有接收日更的阶段原因

位置：[daily_update_and_prune.py:832](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/daily_update_and_prune.py#L832)、
[automation_runner.py:534](../../../apps/server/src/quark_vod/workers/scheduler/automation_runner.py#L534)。

runner 已支持普通任务的 `QV_EVENT_1` 脱敏事件；独立 airing_chase 包装器也已发送。
但日更直接调用业务函数，stage 只写局部报告/普通 stdout，不发送结构化事件。
父进程按设计丢弃普通 stdout，最终留下 partial、exit_code=1、error=null。

当前 05:00 日更确实如此：有 14,317 字节输出，任务事件文件只有 starting/finished，
任务中心无法通过这份收据获知 TMDB 超时或两个分集错误类别。
`daily_update_status.json` 另有报告，但只保留最近一次，未与 run ID 持久关联。

修复应将每阶段的安全结果及终态汇总经现有事件管道发送，并关联 run ID；
不应恢复原始 stdout/stderr 展示或直接透传上游正文和凭据。
验收要启动真实分发子进程，模拟阶段错误后通过 run_detail 取到原因和结果。

## 业务与架构层面的剩余约束

1. **来源数量高于实际独立性。** 当前九个启用节点中，花卷 HTML 与 Spider 同 origin。
   当前早停按 node ID 计算多样性，两 ID 不能证明来自两个独立站点。
   新保鲜已防止未来自动重开节点，但不会自动消除既有重复配置。
   当前 API 进程统计中 mmpanpan、fmcf、多多各 0/2，分别为 HTTP5xx、TLS、challenge；
   样本只有两次，不能外推长期成功率。PanSou 当前 15 插件中 12 活跃、3 失败。
   04:30 保鲜探测为 alive 的站点，也不等于某个影视查询或分享内容可用。
2. **积压规模已超过一两轮任务的处理能力。** 303 个到期项、每轮最多 20 项，
   至少需要 16 个满批次才能遍历一次。现有五次独立追更加一次日更分集阶段，
   理想条件下也约需三个自然日；只记 attempted 不代表新集已出现。
   当前 20 项有新版 marker，其余 283 项没有；新版独立追更尚无部署后自然收据。
   公平轮换修复不能直接解决上游可用性、积压和用户在看优先级之间的取舍。
3. **未知提交需要恢复产品流程，不能自动超时解锁。** 11 条旧意图没有任务 ID，
   保留它们是正确选择。应将可核验状态、人工恢复进度和原任务关联展示清楚，
   使用既有冻结核验/独立恢复候选；不能通过删记录来改善失败计数。
4. **多盘能力的生产验证仍不完整。** 四个新增网盘主要是合成协议回归，
   没有真实账号云写、删除、挂载一致性和设备播放收据，不能宣传为全部生产验收通过。
5. **版本识别与文档有漂移。** 多批应用仍统一返回 3.7.0，必须结合 generation、
   源码摘要和镜像定位；旧 `/home/dong/projects/quark-vod/CLAUDE.md` 仍写前一批 generation。
   正式 workbench 和宿主契约、实际镜像一致，当前不能把旧运维 checkout 当事实入口。
6. **公开播放依赖部署边界。** `/play` 等接口按设计无需 Bearer，可能触发转存，
   面向可信家庭网络或已有访问控制网关；它不是多用户授权系统。
   当前 Hub 契约记录有 Cloudflare Access，本轮没有发现认证绕过，也未验证公网边缘。

这些约束与实现缺陷相互放大：新增/成功统计不精确，会掩盖积压；
阶段错误没进入任务中心，用户难以判断应等待、重新搜源还是人工恢复；
按入口各自拼锁和结果类型，则使局部测试通过也不能保证整条业务链路一致。

## 建议修复与验收顺序

1. 先处理 R01 与 R08，收紧目录删除权和完整枚举；以“未知兄弟对象必须保留”为硬断言。
2. 修复已影响现网的 R02，并处理 R03 的共享锁及写入 CAS；不删生产记录规避规模门槛。
3. 打通 R04 的真实手动执行及 R05/R10 的终态、事件协议，再修 R06/R07 的治理与增量语义。
4. 统一 R09 的媒体短读核验，整理重复/失效搜索源，再观察自然追更、日更和用户设备播放。

新增能力或修复必须以真实任务入口、实际规模和故障分支验收。
本轮未修改应用，以上问题均未标记闭环。

## 本轮验证与复现

当前脚本已适配 4.0 并支持 `--source`，下列命令和现象记录的是历史版本。

固定包反例工具：[current_audit_20261212.py](../../audit_repros/current_audit_20261212.py)。
它清除业务环境继承，在指定任务目录下创建并自动回收临时 SQLite/本地文件；
云操作及 HTTP 响应使用合成对象，不读取生产凭据或生产数据库。
运行前按宿主规则创建并登记 `/tmp/ai-work/` 独立任务目录：

```sh
/path/to/installed/venv/bin/python -B \
  docs/audit_repros/current_audit_20261212.py \
  --work-dir /tmp/ai-work/<registered-task>
```

本轮使用现役发行的解释器和安装包运行，关键结果：

```text
paused_task_real_manual_run: accepted=queued, status=partial, exit=1
publisher_overwrites_new_activation: activation_written=true, final_state_pending=true
repeat_publish_existing_pending: published=1 / 1, actual_files_for_movie=1
generated_pending_ghost_roundtrip: retired=0, source_checks=0
openlist_missing_data / missing_content / truncated_content: 全部被接受
quota_directory_with_unregistered_sibling: remove_calls=1, 整个双文件目录被提交删除
daily_cleanup_two_failed_deletions: complete=true, expiry=(0,2,0)
error_page_counted_readable: readiness=true, canary=1/1
```

另运行现有四个相关回归模块，31 项全部通过：
`test_media_cache` 10 项、`test_workbench_host_results` 5 项、
`test_portal_add_coordination` 4 项、`test_vod_evolution` 12 项。
它们使用源码；上述反例使用已安装包，两者应用 Python 字节一致。
这说明相关既有测试未覆盖本轮反例，不代表修复已经完成。

本轮没有重跑测试全集、前端构建或浏览器，没有真实云写/删除、媒体解码、
全片、用户设备、通知接收或新的自然调度周期验证。
生产 GET 取证会产生正常访问开销和短暂读取锁；没有调用执行类管理接口。
