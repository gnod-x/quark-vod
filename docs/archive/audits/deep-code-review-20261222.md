# 夸克点播深度代码复核（2026-12-22）

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

当时使用的独立复核脚本为 Python 检查（历史路径：`review_sources/20261222/review_probe.py`）和前端检查（历史路径：`review_sources/20261222/frontend_probe.cjs`）。两份脚本不在当前仓库，仅适用于当时的快照、临时目录和合成数据。Python 脚本会向所在目录写入测试数据，前端脚本依赖隔离的 `/review` 挂载。

## 范围与结论

本报告先记录 2026-12-22 的源码复核与第一轮修复（`ef1123f`），随后针对独立深度 review 发现的修复回归与遗漏完成二次修正（`0b29c65698121997624f243b026c1328a14a0ee9`，已推送至 `dev` 并部署为本机现役 `4.0.0-deep-review-r2-20261222`）。

一轮复核确认了三个会造成错误匹配或错误完成结论的高风险点：1080p 清洗会改坏显式集号；追更发布会把 STRM 映射当成 NFO 已完成；超过 500 集的审计会把被截断的目标集称作整季完成。另有一条工作树专属的来源审计问题：深搜去重后，首轮目录枚举错误仍可能被合成成“完整无源”。二次修正进一步关闭了以下回归与漏项：live STRM 缺 NFO 引发 `entry_conflict` 死锁与补写 NFO 不触发刷新/预热（R3）、Smart Play 无早停硬跑 3 轮批检（R6）、电影换源不再拉黑坏源（R5）、预告片过滤误杀含词片名并漏中文/编号预告（R2）、大小写等价标题写脏 `strm_map`（R8）、整季扫描主循环仍为 $O(E \times N)$ 且 `DirectoryIndex` 跨解析器串用缓存（R11）、清理队列其余非瞬态阻塞项（R10）、深搜预算耗尽仍空跑 22s 与重复扫描锁源 hints（R12/R16），以及全库工具未按 `expires_at` 过滤过期死链与默认 `variant`（R13）。

### 证据等级

| 标记 | 含义 |
| --- | --- |
| 合成复现 | 在临时 SQLite 或 mock 依赖下运行实际业务函数，得到可重复结果；没有访问真实网盘或真实片库 |
| 源码确认 | 调用链与条件从当前代码直接成立，但没有完成端到端运行 |
| 条件风险 | 需要文中列明的多个状态同时发生；不能描述成常见或必然故障 |
| 未验证 | 当前没有足够测试证据，不用推断补齐 |

严重度描述的是潜在影响，不是已观察到的生产影响。高表示可能把集号、完成状态或全库清理证据判错；中表示在具体条件下损害可用性、维护活性或用户操作；工具表示只影响离线评估结果。

## 修复状态

| 项目 | 修复结果 | 回归收据 |
| --- | --- | --- |
| R1 | 保留显式集号（含单位数 `E5.1` 与 `E05.1080p`），移除冗余回溯断言 | `test_explicit_episode_survives_1080p_audio_suffix_cleanup` |
| R2 | 电影预告片过滤先剥离作品自身标题，防误杀正片并覆盖常见中英文/编号预告 | `test_movie_trailer_directory_is_not_selected_as_feature`、`test_movie_title_containing_trailer_or_teaser_is_not_rejected` |
| R3 | 区分 STRM 与 NFO 完整性：live STRM 缺 NFO 直接补写不报 `entry_conflict`，补写后仍触发刷新/预热 | `test_episode_entry_requires_valid_matching_nfo`、`test_publish_staged_repairs_missing_nfo_on_live_strm_without_entry_conflict`、`test_airing_chase_nfo_recovery_still_triggers_refresh_and_preheat` |
| R4 | 播放查询排除已被替代收据指向的旧 transfer | `test_cleaned_replacement_never_resurrects_replaced_old_transfer` |
| R5 | 剧集单集换源与 `quality_upgrade` 不拉黑旧分享；整季替换与电影损坏换源仍拉黑旧分享 | `test_single_episode_replacement_does_not_ban_old_share`、`test_season_replacement_bans_old_share`、`test_movie_replacement_still_bans_bad_old_share`、`test_quality_upgrade_replacement_never_bans_working_old_share` |
| R6 | 智能点播对 `reuse_saved` 立即提交、首批命中即早停，最多等 3 轮批检，空候选不误提示 | Vitest `cinema-flow.test.tsx`（含 `reuse_saved`、早停与空候选回归） |
| R7 | 锁源自愈按 variant 隔离，保留有效人工选片并修复对应版本 | `test_locked_share_healing_is_scoped_to_variant` |
| R8 | HEAD 与 GET 共用保存身份校验并回落规范库标题激活，不写脏 `strm_map`；HEAD 非法参数返回 400 | `test_saved_identity_accepts_casefold_equivalent_title_for_head_and_get`、`test_casefold_get_and_head_activate_canonical_title_without_duplicate_strm_map` |
| R9 | 请求超过 500 集时返回不完整，不报告整季完成 | `test_audit_limit_never_claims_unchecked_episodes_complete` |
| R10 | 清理队列退避驱动不可用及非瞬态跳过项，并关闭孤儿已清理队列行 | `test_unavailable_cleanup_rows_back_off_and_release_next_due_slot`、`test_retired_cleanup_rows_do_not_starve_due_queue` |
| R11 | 目录索引按解析器隔离并预计算季级静态画像，整季扫描降为线性 | `test_episode_parser_runs_once_per_inventory_not_once_per_target`、`test_directory_index_isolates_different_transfer_parsers` |
| R12 | 深搜跳过首轮锁源 hints 与已查候选，保留首轮错误且预算耗尽不空跑深搜 | `test_deep_duplicate_cannot_erase_first_inventory_error_for_no_source`、`test_source_evidence_deep_round_skips_first_round_hints_and_candidates`、`test_auditor_skips_deep_search_when_candidate_budget_already_exhausted` |
| R13 | 全库工具改用 schema 4 字段，按 `expires_at` 过滤有效死链并限定默认 variant | `test_locked_share_reads_schema_four_columns_and_filters_dead_source` |
| R14 | 缺失候选单位纳入严格回归，并明确对照分母 | `test_compare_reports_counts_missing_candidates_and_records_source_changes` |
| R15 | 单独比较选中文件/路径/分享/来源变化，不把合法换源伪装成作品回归 | 同上 |
| R16 | fast/deep 共用候选预算对象，预算耗尽后不再发起深搜 | `test_candidate_budget_is_shared_across_fast_and_deep_rounds` |

## 问题清单

### R1 — 1080p 清洗正则会跨过显式集号，导致错集或漏集

**严重度：高。证据：工作树与安装版均合成复现。**

位置：apps/server/src/quark_vod/engine/matching/episode_rules.py:80-92、121-156。噪声正则含无边界保护的“数字 5 或 7 + 点 + 1”，并在显式 SxxExx 解析之前执行替换。

合成输入结果：

| 输入 | 解析结果 |
| --- | --- |
| 山海.S01E01.1080p.mkv | 1 |
| 山海.S01E05.1080p.mkv | 0 |
| 山海.S01E07.1080p.mkv | 0 |
| 山海.S01E15.1080p.mkv | 1 |
| 山海.S01E25.1080p.mkv | 2 |
| 山海.S01E60.1080p.mkv | 60 |

E05.1080p 中的 5.1 被音频噪声规则删掉，之后仍按强证据处理剩余名称。2160p 与 720p 对照未触发该问题。调用链为 classify_by_rules → TransferService.extract_episode_num → source_identity.resolve_inventory → 来源选择、审计与转存。

影响是某些集号可能变成 0 或另一集号；不能把旧 60 集样本里的 48/60 命中率解释成片库漏集率，也没有证明发生过真实错误转存。episode_rules.py 对应函数与安装版一致。

**修复结果：** 音频后缀识别增加显式集号边界保护，E01、E05、E07、E15、E25、E57 配合 1080p 均保持正确集号；回归见 `apps/server/tests/test_source_identity_resolution.py`。

### R2 — 电影来源排序允许 4K Trailer 压过 1080p 正片

**严重度：中。证据：工作树与安装版均合成复现。**

位置：apps/server/src/quark_vod/engine/matching/source_identity.py:719-720、870、1122-1129；apps/server/src/quark_vod/engine/quality/quality.py:118-127；apps/server/src/quark_vod/engine/transfer/transfer.py:248-253。

合成电影包含一个 3 GiB、7200 秒的 1080p 正片，以及一个 650 MiB、115 秒、位于“预告片”目录、名字以 Trailer 结尾的 2160p 文件。当前路径只对剧集筛短片，电影花絮路径也不应用对应过滤；通用发行组后缀清洗去掉 Trailer 后，预告片仍通过电影身份检查。输出顺序是 trailer 在前、movie 在后。

这说明质量分数不能替代“正片/预告片”类型判定。它只证明排序机制会如此工作，不证明片库中此类输入的实际发生频率。

**修复结果：** 电影身份路径增加专用预告片、teaser 与“预告”名称/目录过滤，不复用会误伤剧集正文的整套 extras 规则；合成正片与 4K 预告片回归见 `apps/server/tests/test_transfer_evolution.py`。

### R3 — STRM 已存在但 NFO 写入失败后，追更会跳过补写并进入终态

**严重度：高。证据：工作树与安装版使用真实业务函数及临时 SQLite 复现。**

位置：apps/server/src/quark_vod/integrations/hometheater/vod_automation.py:192-214、287-317、357-368、617-685。

写入顺序是 add_pending_strm → save_strm_map → gen_episode_nfo。若 NFO 写入在 STRM 和映射成功后抛出异常，_present_entry 只检查 STRM 与映射，不检查 episode NFO。下一次发布时该集不再被列为 missing，因此不会再调用 NFO 生成。airing_chase 的刷新/预热登记又只在本轮有 published 内容或 programme_delivery 时执行。

合成故障注入第一次让 NFO 写入抛 OSError。第一次统计为 added 0、errors 1、partial true，STRM 已存在而 NFO 不存在。为模拟排定的下一次到期检查，测试只在合成库把 retry_after 置为 0；第二轮统计变成 added 0、errors 0、partial false，仍然没有 NFO，也没有 refresh/preheat，已完结季的 next_air_date 被设为 9999-12-31。这不是“故障后立即重试”，而是展示到期后状态机如何误判。

当前 _present_entry、publish_staged、airing_chase 与安装版对应函数一致。真实宿主刷新与播放器行为未测。

**修复结果：** `_present_entry` 现在要求 NFO 是常规单链接文件、大小受限、XML 可解析且季集精确吻合；发布时缺失或无效 NFO 会重新生成，生成后仍无效则不允许季完成。回归见 `apps/server/tests/test_automation.py`；依赖 NFO 的既有合成夹具也补齐了合法 NFO。

### R4 — 换源清理新源后，旧 done transfer 可能重新成为播放候选

**严重度：中。证据：数据库查询和合成生命周期复现；完整换源云端流程未验证。**

位置：apps/server/src/quark_vod/engine/transfer/replacement.py:346-405；apps/server/src/quark_vod/infrastructure/database/db.py:530-558；apps/server/src/quark_vod/application/playback/server.py:212-236、582-589。

发布新源时写入 replacement_commits，但旧记录若因云端删除失败仍可保留 done 状态与 remote_path。播放查找只按作品、集号、版本、done 和 remote_path 查记录，没有排除已被 replacement_commits 指向替代关系的旧记录。

合成生命周期先写入旧、新两条 transfer 和替代收据，再把新记录标记为 cleaned 并清空 remote_path。find_done_transfer 随后选中旧 ID 和旧路径。要产生用户可见影响，还需新源发布、旧源清理失败、之后新源又被清理、旧远端仍存在、播放重新走数据库等条件同时满足。

db.py、replacement.py、server.py 相关函数与安装版一致。没有复现“每次换源都会立即回退”，也没有操作真实云文件。

**修复结果：** `find_done_transfer` 排除作为 replacement receipt 旧端的 transfer，避免新候选失效后静默复活旧源；合成生命周期回归见 `apps/server/tests/test_source_replacement.py`。

### R5 — 单集换源会把旧分享整包拉黑 7 天

**严重度：中。证据：源码确认；相关现有单测通过，但本轮未新增整链复现。**

位置：apps/server/src/quark_vod/engine/transfer/replacement.py:401-405。

死源写入只判断旧分享 URL 和新分享 URL 不同，不判断 req.apply_season。因此 wrong_audio 等单集替换也会把整条旧分享写进 dead_sources，过期时间为七天。该分享中的其他集即使仍可用，来源搜索/点播也会把它避开。若新旧文件仍来自同一个分享，已有测试覆盖了不拉黑的分支。

replacement.py 对应函数与安装版相同。没有真实分享使用率或误拦截统计。

**修复结果：** 只有 `apply_season=True` 的整季替换才对不同的旧分享写入全局死源；单集替换只更新当前目标审计。单集与整季策略分别由 `apps/server/tests/test_source_replacement.py` 覆盖。

### R6 — 智能点播在批量检查结束前就提交第一候选

**严重度：中。证据：当前工作树前端源码确认；Vitest 回归已执行，未做浏览器实测。**

位置：apps/admin/src/pages/cinema/useCinema.ts:417-437、530-538。

requestSources 返回候选后以后台任务启动 runBatchInspect；smartPlay 不等待结果，直接提交 rows[0]。因此失效候选、缺集候选或尚未消除身份歧义的第一名可能先进入点播任务，后端仍会再次核验，所以这不是绕过服务端保护。用户实际会看到失败或等待，而界面不会自动跳到随后通过检查的候选。

**修复结果：** 智能点播对 `reuse_saved` 或已确认 `matched` 候选立即提交并异步预检其余候选；其余情况按批次等待并最多继续两轮批检，任一批次命中即早停，空候选不误提示。已通过 Node 22 隔离容器完整前端门禁（TypeScript、lint-format、Vitest、静态资源构建与检查）；未做浏览器实测。

### R7 — 锁源自愈未按 variant 分组，并以默认版本强制重审

**严重度：中。证据：源码确认，具体覆盖效果是条件风险。**

位置：apps/server/src/quark_vod/workers/maintenance/auditor.py:287-294、334-365；apps/server/src/quark_vod/infrastructure/database/db.py:338-349、737-751。

schema 的 source_audits 唯一键包含 variant，但锁源巡检按 cat/title/season/share URL 聚合，查询及 _check_locked_share 都不带 variant。死链清理则会按 URL 把这个作品季下所有版本的对应行改成 dead。更关键的是后续 audit_tv_season(..., force=True) 没有 variant 参数，只重审默认版本，且 force 保存不保留 selected_file。

因此 HDR 来源失效时，可能触发默认版本重搜并覆盖默认版本的人工选源；该后果要求 HDR 行触发自愈、默认版本存在人工 selected_file、强制搜索得到不同结果等条件。按 URL 清除多个版本的同一个失效分享本身可能合理，风险集中在未区分版本的后续重审。

锁源巡检与清理函数和安装版相同；_audit_targets 在工作树增加了深搜，与安装版不完全相同。没有本轮独立运行“只坏 HDR、默认人工锁源被覆盖”的完整夹具。

**修复结果：** 锁源分组和复审均携带 variant，purge 限定版本；force 保存保留有效人工 selected_file，失效锁源仍可自愈。默认版本 cursor hash 保持兼容，非空 variant 独立隔离。回归见 `apps/server/tests/test_search_quality.py`。

### R8 — HEAD 和 GET 对标题大小写的身份标准不同

**严重度：中。证据：工作树与安装版运行相同的合成查询/解析路径；完整 HTTP 状态矩阵未验证。**

位置：apps/server/src/quark_vod/engine/matching/identity.py:18-22、88-90；apps/server/src/quark_vod/infrastructure/database/db.py:530-558；apps/server/src/quark_vod/api/media/media_api.py:60-71；apps/server/src/quark_vod/application/playback/server.py:294-306。

find_done_transfer 用 casefold 匹配标题，因此可以从数据库找出 Summer (2020)；GET 后续 _finish 用严格 Work 相等，SUMMER (2020) 与存储标题不相等。合成运行中，数据库确实找到 transfer，但 saved playback 随后抛 transfer_result_changed。HEAD 分支直接查数据库并生成 URL，不走同一个严格 _finish 检查。

这证明两个内部路径的身份规则不一致，不等于已经证明所有反代/浏览器都会看到特定 302/503 组合。若存在同 casefold 的热缓存，其他路径也可能改变结果，本轮没有跑完整矩阵。

**修复结果：** HEAD 和 GET 使用相同的保存作品身份 helper，标题比较沿用规范的大小写折叠与年份约束；HEAD 不调用 GET 的播放准备副作用。身份和 HTTP 回归见 `apps/server/tests/test_standalone_playback.py`、`apps/server/tests/test_playback_coordinator.py`。

### R9 — 501 集请求只检查前 500 集，却能返回整季成功

**严重度：高。证据：工作树与安装版合成复现。**

位置：apps/server/src/quark_vod/workers/maintenance/auditor.py:100-103、193-235、262-267。

_audit_targets 把请求集列表截为前 500 项；最终完整性又只按截断后的 targets 计算。合成请求 1..501，让每个实际访问目标都返回 2160p，结果是 result_ok=true、result_4k=true、状态 checked files 500/500。第 501 集从未检查。

本轮复现针对纯函数审计流程；不是 501 集真实分享端到端转存。深搜改动使工作树 _audit_targets 与安装版函数不同，但 500 项截断和截断后计算完整性的行为在两边都得到复现。

**修复结果：** 先保留完整请求数，再限制实际目标到 500；超过上限时不走完整缓存捷径，状态列出 checked/total 或 limit，整体 complete 必为 false。回归见 `apps/server/tests/test_search_quality.py`。

### R10 — 清理队列前 100 条驱动不可用时，会反复挡住后续任务

**严重度：中。证据：工作树与安装版使用临时 SQLite 复现。**

位置：apps/server/src/quark_vod/infrastructure/database/db.py:664-667；apps/server/src/quark_vod/workers/cleanup/cleanup.py:754-798。

run_cleanup 每轮只取最早的 100 条到期记录；驱动不可用时在 774-777 行跳过，没有调用 defer_cleanup。合成队列有 101 条，前 100 条的 driver_factory 均抛不可用，第 101 条对应可处理的可能性没有得到尝试。运行结果为 attempted 100、skipped 100，最早记录仍在队列首位，第 101 条仍未触达。若前 100 条持续不可用，同样的排序就会持续重选它们。

该结果说明维护活性风险，不证明第 101 条一定能成功删除，也不表示会误删。cleanup.run_cleanup 与安装版相同。

**修复结果：** 非 dry-run 时将驱动不可用项延后 3600 秒；100 项坏驱动不再长期堵住第 101 项。临时 SQLite 队列回归见 `apps/server/tests/test_transfer_evolution.py`。

### R11 — 整季冷匹配保留平方级重复扫描

**严重度：中。证据：工作树与安装版合成计数复现。**

位置：apps/server/src/quark_vod/engine/matching/source_identity.py:423-458、621-663、701-710、852。

每个 episode 的 resolve_inventory 都重新计算整份目录 fingerprint，并在 _select_candidates 里扫描全目录。episode parse cache 可以复用部分解析，但不能消除每个目标集重复遍历 N 个文件。

本轮计数器只包装 extract_episode_num，在每个文件为一集的明确命名样本中得到：

| 集数 | extract_episode_num 调用数 |
| ---: | ---: |
| 20 | 610 |
| 40 | 2,420 |
| 80 | 9,640 |

这是指定调用点的次数，不是耗时、全部循环次数或模型请求数。旧报告中的 400/1,600/6,400 不是本轮可复现的精确值，应以本表替换。source_identity.py 有未提交修改，但当前与安装版都出现相近的超线性增长。

**修复结果：** 目录索引按清单 revision 与 season 复用集号解析和结构证据；调用方每份清单只计算一次 inventory fingerprint，再按 episode 复用索引。80 个目标/80 个文件的 parser 调用数现为 80；回归见 `apps/server/tests/test_source_identity_resolution.py`。

### R12 — 深搜去重后，首轮目录枚举错误仍可能被误合成 no_source

**严重度：高但条件受限。证据：仅当前工作树 source_evidence 业务函数合成复现；退库全链未验证。**

位置：apps/server/src/quark_vod/integrations/hometheater/vod_automation.py:30-98；退库入口 539-567。

首轮搜索完整且返回一个候选，但该候选目录枚举超时，首轮 evidence 记录 errors=1。深搜仍返回同一候选；代码按首轮 URL 把它从第二轮 results 中剔除。第二轮因此没有目录错误，deep_evidence.complete 为 true。合并结果在 75 行只按深搜 complete 和 deep_report.partial 重置 complete；82 行虽把首轮错误加回 errors，却没有用 errors 阻止 no_source。94-97 行据此可写入 no_source。

合成输出为 found 为空、covered false、complete true、errors 1、no_source true、reasons 同时含 source_budget 与 source_missing，并保存一条 no_source。这里“首轮搜索完整”与“候选目录枚举完整”是两种不同事实；本次触发依赖的是后者失败。

retire_ghosts 另要求完整来源矩阵，并检查目录文件、保护标记、done transfer 和并发变化。本轮没有构造这些条件并运行整个退库流程，因此不能写成已经证明会退生产目录。工作树的 source_evidence 与安装版不相同；这是 Search Recall Phase 1 未提交代码中的工作树问题。

**修复结果：** 最终 `complete` 同时要求首轮和深搜 evidence 完整、无错误且深搜报告未 partial；URL 去重不再洗掉首轮 inventory error，`no_source` 因而不会写入。合成证据回归见 `tests/integration/test_search_recall_phase1.py`。完整退库链仍未执行。

### R13 — 全库审计工具用错死链与 transfer 字段名，异常被静默吞掉

**严重度：工具。证据：schema 4 隔离库合成复现；工具仅存在于未跟踪工作树文件。**

位置：tools/library_source_audit.py:253-292；权威 schema 为 apps/server/src/quark_vod/infrastructure/database/state_schema.py 与 db.py。

schema 4 的 dead_sources 列叫 source_url，工具查询 url；transfers 没有 share_title，工具查询 share_url, share_title。两处都捕获 sqlite3.Error 后继续。合成数据库证明 dead_sources 查询报错；有 source_audits 行时，工具仍会返回已列为死链的 share。只存在 transfer fallback 时，因 share_title 不存在而忽略该路径。

这会污染离线审计的锁源集合，不会直接写生产库。当前未跟踪工具不是安装版功能。

**修复结果：** 死源读取使用 `source_url`，transfer fallback 使用真实 `title` 列；schema/SQL 错误现在抛出明确 audit error。合成 schema 4 回归见 `tests/integration/test_search_recall_phase1.py`。

### R14 — compare_reports 对候选缺失单位不报严格回归，候选分母变小

**严重度：工具。证据：合成 baseline/candidate 报告复现。**

位置：tools/library_source_audit.py:656-730。

基线含 A、B 两个 complete 单位，候选只有 A。比较时 ID 并集包含两项，但缺少任一侧的单位在 670-671 行被跳过，不进入 strict_regressions。候选统计又以候选文件自身 len(after) 为率的分母。

复现结果仍显示 total_units=2、candidate_units=1、failure_category_migrations 中有 missing_candidate: 1，且 delta_fully_transferable=-1；所以不是完全看不见 B 消失。错误在于 strict_regression_count=0，候选率为 1.0，不能据此证明没有回归。

**修复结果：** baseline 有而 candidate 缺的单位加入 `missing_candidate` strict regression；报告明确给出 baseline/candidate/missing 数量、候选自身分母及 union denominator。合成对照回归见 `tests/integration/test_search_recall_phase1.py`。

### R15 — identity signature 只比作品标签，不比实际选中文件

**严重度：工具。证据：合成 compare_reports 复现；不证明业务选择器错选。**

位置：tools/library_source_audit.py:651-653、674-685。

_identity_signature 只含 work_title、year、season、episode。候选报告中的 file_name、relative_path、share_code 改变时，signature 仍可相同。将 A 文件替换成 B 文件但保留单位标签后，工具不会报告 identity_changes。

这表明评估工具缺少来源变化证据，不代表 A、B 必然是不同作品，也不应把所有合法换源判为回归。

**修复结果：** 新增 `selected_source_changes`，比较 file name、relative path、share code 与 origin；作品身份兼容时单列来源变化，不把正常换源自动计为身份回归。合成回归见 `tests/integration/test_search_recall_phase1.py`；仍不能替代人工核验真实评估样本。

### R16 — 全库审计工具每轮重置预算，与正式 auditor 预算语义不同

**严重度：工具。证据：静态对照；本轮未重新运行预算差异夹具。**

位置：tools/library_source_audit.py:24、456-479；apps/server/src/quark_vod/workers/maintenance/auditor.py:193-235。

工具在每次 run_round 里将 viable/raw_checked 归零，正式 auditor 的 viable_checked、raw_checked、total_candidates_checked 则在 fast/deep 轮次之间共用。候选顺序不同会让两者检查到不同位置。旧复核样本曾报告工具越过首轮六个无匹配候选看到第七个；本轮只确认预算实现不同，没有把旧样本当本轮独立复现。

**修复结果：** fast/deep round 共用 `CandidateBudget`，分别约束有效候选、原始候选和总候选，单位报告保留预算计数。合成跨轮回归见 `tests/integration/test_search_recall_phase1.py`。

## 对先前结论的校正

1. 旧的 python unittest discover 报告了 15 个失败、3 个错误，但单进程复用了模块级 config 和临时片库。项目 Makefile/CONTRIBUTING 要求每个测试文件独立进程。本轮按该入口跑完后，109 个文件全部通过；旧失败不能作为这些业务缺陷的证据。
2. auditor 深搜重新赋值 search_complete 不能单独判成 bug。search_report_with_deep 合并两轮结果并保留首轮 partial。本轮确认的问题在当前工作树的 vod_automation.source_evidence：它按 URL 去重后没有把首轮 inventory error 纳入最终 complete 判定。
3. 替代旧 transfer 回退只在多项条件同时成立时可能发生；不能概括成“换源后立刻回退”。
4. 整季匹配重复调用准确计数应是 20/40/80 集对应 610/2,420/9,640 次，而不是旧报告的 400/1,600/6,400。它们是特定函数调用数，不是时长。
5. HEAD/GET 复现证明内部 lookup 与最终 Work 比较标准不同；本轮没有把早先 HTTP 302/503 矩阵当作新的 HTTP 验收。
6. 评估工具发现候选单位缺失时，migrations 与 delta 已提示回归；遗漏点是 strict_regressions 和候选分母解释，不是报告完全不显示。
7. 1080p parser 与 movie trailer 结果证明确定性边界问题，不代表整库漏集/错配比例。

## 做得扎实的部分

- transfer_confirmation.SaveConfirmation 将持久保存意图与未知结果恢复放在同一路径；按原任务、目标目录、fid、大小和账号绑定重新核验，再更新 transfer。相关位置：apps/server/src/quark_vod/engine/transfer/transfer_confirmation.py:90-100、179-249。
- 播放任务使用有界 registry，最多 16 个 pending key、4 个 worker；同 key 请求可复用任务，等待超时不等于取消云端保存。相关位置：apps/server/src/quark_vod/application/playback/playback_jobs.py:15-42。
- 播放路径会再次核对 transfer 状态、remote path、持久驱动和运行 generation；媒体缓存也用 epoch 防止失效前的在途请求写回新缓存。相关位置：apps/server/src/quark_vod/application/playback/server.py:212-236、apps/server/src/quark_vod/infrastructure/cache/media_cache.py:64-84。
- 清理边界会重建准确 owner 和阻塞引用集合，并在删除前验证精确路径、共享目录及登记对象；本轮发现的是队列公平性，不是清理校验薄弱。相关位置：apps/server/src/quark_vod/workers/cleanup/cleanup.py:437-510、596 及之后。
- schema、variant、账号 owner、CAS 和 save intent 有明确持久模型；本轮问题集中在跨阶段状态完整性、版本范围和边界输入，而不是缺乏基础安全门。

这些优点来自源码抽查与离线测试，不代表真实云端授权、云写、删除、挂载或设备播放通过。

## 验证收据与边界

- Python 离线回归按项目 `Makefile` 逐文件独立进程运行（使用含 `opencc` 的现役发行只读 venv 解释器与源码 `PYTHONPATH`、`VOD_ENV_FILE=""`、`AI_PARSE_ENABLED=false`、`SELFHEAL_ENABLED=false`），覆盖全部 109 个现有测试文件（108 个 unittest 文件 + `apps/server/tests/test_name_parser.py`）。
- 前端门禁在断网 `node:22-bookworm-slim` 容器内执行 `npm run typecheck`、`npm run lint-format`、`npm test`、`npm run build`、`npm run check`，并验证内容寻址静态资源产物与后端白名单一致。
- 合成复现与离线回归不访问真实云 API；未运行完整 `require_matrix=true → retire_ghosts` 退库链，未做真实网盘读写、设备播放、自然调度或生产故障率判断。

## 当前交付边界

二次修正提交 `0b29c65698121997624f243b026c1328a14a0ee9` 已推送至 `dev` 并部署为本机现役 `4.0.0-deep-review-r2-20261222`（发行目录 `/home/dong/releases/quark-vod/4.0.0-deep-review-r2-20261222`，唯一 worker PID `1179850`，现存完整回滚目标 `4.0.0-deep-review-20261222` / `4.0.0-ui-polish-20261220`）。离线 109 个 Python 测试文件（1,675 项 unittest + 39 项解析脚本）、Node 22 前端 13 文件 / 212 项 Vitest、三端 19 项安装校验、双代隔离恢复演练及双入口线上只读验收全部通过；未执行真实云端写入、实体设备播放与自然调度专项验收，未打公开 Release 标签。
