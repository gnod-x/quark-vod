# 搜索召回与全库对照

本阶段的 NFO TMDB 别名回填、第二阶段深搜、低信息量别名保护与 `tools/library_source_audit.py` 已随 `4.0.0-deep-review-20261222` 部署到本机。2026-12-22 的完整回归、构建、独立安装、恢复演练和线上只读验收见[深度代码复核报告](deep-code-review-20261222.md)与[本机部署收据](/home/dong/releases/quark-vod/4.0.0-deep-review-20261222/verification/)。NFO 回填仍默认 dry-run；隔离审计文件写到 `/tmp/ai-work/`。

## NFO 别名回填

```bash
quark-vod nfo backfill-aliases --root /path/to/cinema2 --output-json /tmp/ai-work/nfo-aliases.json
quark-vod nfo backfill-aliases --root /path/to/cinema2 --category 国产剧集 --limit 20 --apply
```

命令通过当前 TMDB key resolver 读取 key，绝不把 key 写进报告。`--delay` 默认 0.2 秒，`--timeout` 默认 12 秒。`--apply` 只在 TMDB 响应成功、ID 一致且缺少候选别名时追加 `<aka>`。原子写入无法保留文件属性或检测到源文件变化时停止。

## 深搜行为

普通 `search_report` 和实时播放沿用 7.5 秒预算。管理接口 `/api/admin/search-debug` 可显式使用 `deep=true`。后台搜源在首轮没有评分至少 85 的候选，或严格文件核验未覆盖目标时再补搜，第二阶段最多使用 22 秒并跳过首轮已完整执行的 query。两轮的 partial、deadline 与 degraded node 状态合并保留。候选 inventory 错误也参与完整性判定：即使深搜按 URL 去重遇到同一候选，首轮枚举错误仍会阻止 `complete` 和 `no_source`。

## 隔离全库审计

审计器按 `(cat, title, season)` 聚合 `strm_map`，计算每个作品/季的全部目标集。`--db` 始终以 SQLite `mode=ro` 打开。审计对齐 `auditor.py` 语义：先检查已有锁源（最多 2 个），未全覆盖时再搜索并按死链/无视频补位规则核验候选（fast/deep 共用最多 6 个有效源 / 12 个原始候选预算）；启用 `--deep-search` 时仅在首轮仍未全覆盖时补搜。它最多并发两个只读分享检查，不调用云写接口。持久 share cache 以 `(share_hash, season)` 隔离分享文件清单及死链状态，并以 `(unit_id, config_fingerprint, identity_hash, deep)` 隔离搜索结果，不存分享访问口令、Cookie、API key 或文件 token。审计结果记录候选搜索 query、节点摘要、身份拒绝原因及精确选中文件名。schema 不兼容或 SQL 错误会显式失败，不当作无锁源继续评估。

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
