# 搜索召回与全库对照

本阶段的 NFO TMDB 别名回填、第二阶段深搜、低信息量别名保护与 `tools/library_source_audit.py` 已随 `4.0.0-deep-review-20261222` 部署到本机。2026-12-22 的完整回归、构建、独立安装、恢复演练和线上只读验收见[深度代码复核报告](deep-code-review-20261222.md)与[本机部署收据](/home/dong/releases/quark-vod/4.0.0-deep-review-20261222/verification/)。NFO 回填仍默认 dry-run；隔离审计文件写到 `/tmp/ai-work/`。

## NFO 别名回填

```bash
quark-vod nfo backfill-aliases --root /path/to/cinema2 --output-json /tmp/ai-work/nfo-aliases.json
quark-vod nfo backfill-aliases --root /path/to/cinema2 --category 国产剧集 --limit 20 --apply
```

命令通过当前 TMDB key resolver 读取 key，绝不把 key 写进报告。`--delay` 默认 0.2 秒，`--timeout` 默认 12 秒。`--apply` 只在 TMDB 响应成功、ID 一致且缺少候选别名时追加 `<aka>`。原子写入无法保留文件属性或检测到源文件变化时停止。

## 深搜行为

2026-12-23 源码在原预算内对低分候选作有限补查。常规候选少于 12 个时，影院和 `source_selection.ranked` 各自最多补入两个符合来源类型、精确年份及别名或完整拼音首字母线索的分享。剧集另需证明季号覆盖。检索模型可以调整顺序，保留已有确定性命中。只有完整文件身份核验成功才可用于转存。

首轮 `search_report` 维持 7.5 秒快搜，快搜命中的实时点播立即继续转存，不增加深搜等待。实时 `/play` 在快搜候选为空或全部失败后，仅当总搜索预算剩余至少 15 秒且 `deep_search_allowed(report)` 允许时升级一次。深搜以 `first_report=report, force=True, use_cache=False` 调用，默认最多 22 秒，实时调用会按剩余预算进一步缩短；不会突破原有节点健康门禁。

快搜和深搜共用 `playback_candidates.plan_candidates` 的缓存裁剪、最多三个有界预览与画质排序。深搜传入已有 report，并按分享 scope_key 排除已经尝试的源；它有独立的最多 12 个候选 / 6 次真实尝试预算，仍受同一个绝对 deadline 约束。最终错误使用深搜报告的 partial 状态；深搜异常保留首轮结果并标记未完成，不冒充查无片源。

影院 `POST /api/admin/cinema/sources` 增加可选严格布尔 `deep`。显式 true 时升级一次；默认快搜经过规则筛选后 passed + ambiguous 为零时自动升级一次。返回 `deep_searched`（本次是否尝试深搜）和 `can_deep_search`（本次尚未深搜且健康门禁允许）；失败时保留快搜候选、partial=true，不在同一请求中重试。候选区和空结果区提供“深度查源”，智能点播在快搜及批量检查没有可用候选时，根据该标记自动深搜并重新检查一次。作品/季集变化沿用 generation 和 Abort 隔离。

后台搜源仍在首轮没有评分至少 85 的候选，或严格文件核验未覆盖目标时再补搜。管理接口 `/api/admin/search-debug` 保留显式 `deep=true`。第二阶段跳过首轮已完整执行的 query，两轮 partial、deadline 与 degraded node 状态合并保留。候选 inventory 错误也参与完整性判定：深搜按 URL 去重遇到同一候选时，首轮枚举错误仍会阻止 complete 和 no_source。

相关回归见 `apps/server/tests/test_search_recall_ticket_b.py`、`tests/integration/test_search_recall_phase1.py`、`apps/server/tests/test_playback_coordinator.py` 与 `apps/admin/test/cinema-flow.test.tsx`。本机部署范围见[匹配器 4 验收](source-identity-validation.md#本机上线与验证)。

## Ticket B 离线验收（2026-12-22）

- Python：35 个受影响 unittest 文件、683 项全部通过；另运行 `test_name_parser.py` 的 39 项断言，全部通过。使用隔离临时 venv、当前工作树源码及本机既有依赖，命令入口为 `python3 -BI -m unittest discover -s tests -p <文件名>`，不连接真实网盘。
- 前端：Node 22 `--network none` 容器按顺序执行 typecheck、lint-format、完整 Vitest、build、check，13 个文件 / 217 项全部通过；构建校验仍为 10 个 SHA-256 哈希资源，CSP 与零内联脚本契约未改变。
- 补齐回归覆盖两个拆包 E01–E04、四个粘性源、后台轮转无跳过、高清主包保留；标题链路覆盖门户检查、精确 fid 选择、resolve 与 replace。深搜覆盖快搜命中零升级、空结果和失败救回、预算限制、分享 scope 去重及 UI 迟到响应。
- `git diff --check` 通过。未修改两项 schema，未运行全局保留扫描，未提交或部署；本任务临时环境及新建 Python 缓存在收尾时回收。以上是离线验证，不代表真实云写或设备播放验收。

## 隔离全库审计

审计器按 `(cat, title, season)` 聚合 `strm_map`，计算每个作品/季的全部目标集。`--db` 始终以 SQLite `mode=ro` 打开。它最多并发两个只读分享检查，不调用云写接口。持久 share cache 以 `(share_hash, season)` 隔离分享文件清单及死链状态，并以 `(unit_id, config_fingerprint, identity_hash, deep)` 隔离搜索结果，不存分享访问口令、Cookie、API key 或文件 token。schema 不兼容或 SQL 错误会显式失败，不当作无锁源继续评估。

Phase 2 Ticket A 的源码将预算与 `auditor.py` 对齐：先检查已有锁源（工具最多两个；服务端审计在 Ticket B 扩展为最多四个），未全覆盖时再检查候选；fast/deep 共用最多六个 `matched` 包与十八个原始检查名额。`matched` 必须至少命中一个目标集，有视频但零命中记为 `unmatched`，错误、死链或空包只消耗原始检查名额，重复跳过不消耗名额。启用且允许既有深搜时，快搜最多先检查十二个，余下名额优先检查深搜新发现的分享；实时播放深搜行为见上节。报告的 `candidate_budget` 使用 `matched`、`raw`、`total` 与对应上限，另外保留有视频分享数、身份拒绝原因及精确选中文件名。回归见 `tests/integration/test_library_source_audit_ticket_a.py` 与 `tests/integration/test_search_recall_phase1.py`。本次 Ticket A 仅修改源码与离线测试，未执行部署或新的全库在线评测。

上线前需先构建两个隔离配置快照并保存基线结果。下面命令中的路径和 JSON 文件由运行者提供，工具不修改配置文件。

```bash
WORK=/tmp/ai-work/quark-vod-recall-20261220
DB=/path/to/read-only-state.sqlite3
LIBRARY=/path/to/cinema2
SHARE_CACHE="$WORK/share-cache.sqlite3"

python3 tools/library_source_audit.py audit \
  --db "$DB" --cinema2-dir "$LIBRARY" \
  --search-config /path/to/baseline-search.json \
  --share-cache "$SHARE_CACHE" --workers 2 \
  --out "$WORK/baseline.json"

python3 tools/library_source_audit.py audit \
  --db "$DB" --cinema2-dir "$LIBRARY" \
  --search-config /path/to/candidate-search.json \
  --share-cache "$SHARE_CACHE" --workers 2 --deep-search \
  --out "$WORK/candidate.json"

python3 tools/library_source_audit.py compare \
  --baseline "$WORK/baseline.json" --candidate "$WORK/candidate.json" \
  --out "$WORK/paired-compare.json"
```

失败样本可导出成 JSON 列表，成员可写完整 `unit_id`，或写 `cat`、`title`、`season` 对象。用 `--only-units-file /path/to/units.json` 限定重跑范围。`--offline-only` 只读取指定配置指纹和 deep 标志下已有搜索结果，并从共享 cache 读取已有分享清单，不请求搜索节点或网盘。

`compare` 输出完全、部分和不可转存率、集数覆盖率、失败类别迁移、严格回归清单与新增命中抽样。baseline 有而 candidate 缺失的单位会列为 `missing_candidate` 严格回归；报告显示 baseline、candidate、缺失数量及 candidate/union 分母，避免缩小分母掩盖消失单位。严格回归还包括基线完全覆盖而候选不再完全覆盖的单元、单集匹配丢失以及选中文件作品/年份/季集身份不兼容的变化。兼容作品的文件名、相对路径、分享码或来源变化单列在 `selected_source_changes`，不自动算作身份回归。新增样本保留作品、年份、季集、分享码和精确文件名以供人工复核。

运行方式建议先用 `--limit` 做小样本核验，再分别跑基线和候选全库。始终使用只读数据库快照、相同的 NFO 根目录、相同的 share cache 和不超过两个 worker。不要把输出结果当成任何云端保存授权。
