# Spider 离线基准格式

`tools/spider_benchmark.py` 只读取本地冻结的 JSON 记录并计算汇总指标；它不发起搜索请求、不读取生产搜索配置，也不打开分享链接。仓库目前没有可用于 P6 的 30 条人工确认真值数据，因此本文只定义输入格式，不代表基准已运行或结果已达标。

真实基准清单必须包含至少 30 条不同作品记录，顶层 `provenance` 为 `real`。每条记录需由人工确认并设 `reviewed: true`，包含作品名、年份、季、集和版本字段；电影的季/集可填 `null`。版本字段描述待匹配的版本，但不能把同一作品拆成多个样本；评估器按年份、季、集及规范化片名/别名拒绝重复作品。每条真值至少包含一个人工确认的候选指纹。提交字段的简表见[真实样本提交格式](spider-benchmark-intake.md)。

候选使用 `sha256:<64 位小写十六进制>` 指纹。`tools/spider_benchmark.py` 的 `candidate_fingerprint()` 接受严格限定的 HTTPS `pan.quark.cn/s/<分享码>` 链接：只允许 ASCII 分享码字符；拒绝其他域名、协议、端口、额外路径、query 参数、百分号编码及含糊片段。可选片段只能是单个 `#pwd=NNNN`，仅用于校验，计算身份时会完全忽略；域名大小写归一，分享码保留大小写。函数只返回 SHA-256 指纹，不返回或写入原始链接、分享码或口令。采集端应在内存中调用该函数，并仅将返回指纹写入清单。清单不得含 URL、分享地址、链接、密码、Cookie、令牌或凭据。指纹能避免把分享链接写进清单或汇总报告，但不替代正确的真值标注，也不是对低熵数据的通用匿名化保证。

每个 sample 包含以下字段：

- `sample_id`：唯一、不含个人信息的短标识。
- `reviewed`：人工核验标记。
- `work`：`title`、`aliases`、`year`、`season`、`episode`、`variant`。
- `truth_candidate_fingerprints` 和 `observed_candidate_fingerprints`：去重后的候选指纹数组。
- `elapsed_ms`、`partial`、`rate_limited`：该作品一次完整搜索轮次的诊断。
- `node_reports`：各节点的 `status`（`found`、`not_found`、`partial`、`unavailable` 或 `skipped`），以及可选的 `partial`、`rate_limited`、`http_status`。

评估会计算样本级候选 precision/recall 汇总、P50/P95 延迟、节点成功率、partial 比例和限流比例。partial 或限流样本仍计入延迟与覆盖率，但不计入 precision/recall；跳过的节点不计入节点成功率分母。输出只包含聚合数值，不包含 sample ID、作品名或候选指纹。

可以在同一条命令上加质量门禁。门禁只比较已经读取的汇总指标，不会补采样、重试或访问任何网络；全部阈值可选，指定的阈值有一项不满足时进程返回 3，输入格式错误仍返回 2。比例阈值使用 0 到 1 的小数，延迟阈值单位为毫秒：

```bash
python3 -B tools/spider_benchmark.py \
  --min-precision 0.80 \
  --min-recall 0.80 \
  --max-p95-ms 5000 \
  --max-partial-ratio 0.20 \
  --max-rate-limited-ratio 0.05 \
  /path/to/reviewed-real-spider-benchmark.json
```

输出中的 `gate` 包含 `passed`、实际使用的 `thresholds` 和脱敏的 `failures`（指标名、期望值、实际值）。没有真实样本时不能通过降低门槛或使用 fixture 代替 P6 真值；生产入口仍强制要求至少 30 条人工审核的 `real` 样本。

运行方式：

```bash
python3 -B tools/spider_benchmark.py /path/to/reviewed-real-spider-benchmark.json
```

生产评估入口固定要求 30 条以上 reviewed real 样本；测试用的 fixture 模式只通过 Python 单元测试显式启用，不提供 CLI 开关。`provenance` 与 `reviewed` 是审计声明，工具无法独立证明其真实性。只有当真值来源和样本审核记录可追溯时，评估汇总才可作为 P6 证据。历史搜索结果或合成 fixture 不得标成真实 Spider 基准。
