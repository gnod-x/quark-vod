# 跨端契约

[v1/engine.ts](v1/engine.ts) 是公开类型入口。[Python 模型](../apps/server/src/quark_vod/api/client/contracts_v1.py)和 [SDK 校验器](../packages/sdk/src/engine/validation.ts)共同执行 v1 约束。设备 HTTP 目前只开放能力查询与已存片库，点播使用合成引擎验证。

## v1 数据边界

[JSON Schema 2020-12](schemas/v1/) 按文件声明主模型，相关类型在 `$defs`。所有对象拒绝未知字段。引用由本地文件解析，`$id` 只标识 Schema。实际授权、快照有效期、页内引用唯一性、偏移量加法和目标一致性由运行时检查。

| Schema | 约束 |
| --- | --- |
| [设备能力](schemas/v1/capabilities.schema.json) | 版本为 1，HTTP 必须携带 `scope`。进程内引擎单独提供作用域，能力对象只含版本及两个布尔开关 |
| [规格与证据](schemas/v1/media-spec.schema.json) · [作品与已存记录](schemas/v1/work-identity.schema.json) | 未知规格为 `null`，每项提示单独标注来源。标签为 1–256 个 Unicode 码点，拒绝纯空白、路径分隔符、控制符和换行，保留合法首尾空格。旧记录允许空分类。季集为 0–2147483647，大小为正安全整数或 `null` |
| [片库分页](schemas/v1/library-page.schema.json) · [选片分页](schemas/v1/choice-page.schema.json) | 选片每页至多 100 项。`inventory_complete` 独立表示清单完整性，`has_more` 为真时必须有下页引用，否则游标为 `null` |
| [点播意图](schemas/v1/playback-intent.schema.json) · [任务、目标与会话](schemas/v1/playback-job.schema.json) | 意图只规定两个字符串。提交时再核对操作号和选项。处理中及已保存状态不带原因或修订，`preserved`、`needs_review`、`failed` 必须有非空原因，只有 `ready` 携带媒体修订 |
| [错误分类](schemas/v1/contract-error.schema.json) | [错误码](v1/errors.ts)唯一决定恢复动作和可否重试。只允许安全读取按 `retry_later` 重试。写入未确认时按原号查询。设备 HTTP 保留单字段 `detail`，SDK 按状态与请求路径分类，不读取错误正文 |

设备作用域、选片游标及任务、媒体、会话等引用使用 1–128 个 ASCII 字母、数字、`_` 或 `-`。片库游标另有固定长度。错误对象只含 `code`、`recovery_action`、`retryable`，不得附带路径、凭据或上游响应。

## 已存片库分页

`GET /api/client/v1/library` 每页最多 50 条，按保存记录 ID 降序。每个请求只接受一种位置参数，各参数只能出现一次。响应仍为 `contract_version: 1`，含当前 `scope` 和 `items`。

| 查询与 SDK 入口 | `offset` | `next_offset` | `next_cursor` |
| --- | --- | --- | --- |
| 省略参数或 `?offset=N`，`listSaved(N)` | 请求位置，默认 0 | 有后页时为当前位置加本页条数，否则为 `null` | 有后页时为游标，否则为 `null`。旧服务可省略此字段 |
| `?cursor=…`，`listSavedAfter(cursor)` | `null` | `null` | 有后页时为新游标，否则为 `null`。此字段必须存在 |

偏移量是 0 到 2147483647 的十进制整数。游标为 76 个 URL 安全的 Base64 字符，原样传回签发它的设备 API。返回非空游标的页必须有 50 条。设备授权失败返回 HTTP 401。授权通过后，混用位置参数、游标畸形、游标认证失败或作用域不符均返回 HTTP 400 `invalid_cursor`。重新授权或服务重启后从首页刷新。

## 离线核对

[共享样例](fixtures/v1/) 以 `valid`、`legacy-compat`、`invalid` 分组，组内按类型列出完整值。[selection.json](fixtures/v1/selection.json) 保留原结构，A 为 HDR10+，B 为 SDR，选择 B。新增字段或类型时同步更新两端、Schema 和样例。

在根目录运行 `python -BI tests/contracts/test_v1_contracts.py`。CI 必须安装 `apps/server[test]`。测试逐条核对 [Python 子集校验器](../tests/contracts/schema_subset.py)与 `Draft202012Validator` 的结果。新版使用本地 `referencing.Registry`，旧版解析器也只允许已登记文档。最小运行镜像缺少 `jsonschema` 时，非 CI 测试改用标准库实现，仍检查全部样例与 Python 模型。增加 Schema 关键词时须同步支持子集校验和正反例。

运行 `make client-test` 和 `make client-integration PYTHON=python` 核对 SDK。Node 22.13+ 消费真实 FastAPI 响应，Python 再校验 SDK 输出的片库页、意图、目标、会话及错误分类。

[Rust vod-models](../core/crates/vod-models/src/v1.rs) 当前只核对 `PlaybackIntent` 的往返和推导 Schema。其余 v1 Schema 与样例已就绪，待在有 Cargo 的环境接入 Rust 测试。
