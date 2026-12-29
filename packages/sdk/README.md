# 客户端 SDK

首发 Android TV 的产品目标是独立运行，不依赖 Python 服务端。SDK 先固定平台无关的用例、契约和意图恢复；远程 Python 适配器是可选运行模式，本地引擎适配器和 Android 绑定需要按独立电视主线逐步实现。当前 SDK 的真实能力与测试边界见下文，不能把测试引擎或只读适配器当成已完成的本地点播能力。

[SDK 源码](src/) 是平台无关的 TypeScript SDK，[电视](../../apps/tv/)、[移动](../../apps/mobile/)和[桌面](../../apps/desktop/)各自保留独立的应用目录。当前只有公共层可运行，没有应用安装包。SDK 不依赖 React Native、Android、浏览器、Node、管理台或网盘运行时。

应用统一从 [@quark-vod/sdk](src/index.ts) 导入。[引擎边界](src/engine/index.ts)引用[公共契约](../../contracts/v1/engine.ts)，[用例](src/usecases/)只依赖引擎和[宿主接口](src/ports/)；[远程适配器](src/adapters/remote/)与[本地适配器](src/adapters/local/)由宿主按模式装配。[设备状态](src/state/)与服务端数据库分开。[播放器接口](../player/src/index.ts)和[共享样式](../ui/src/index.ts)由应用装配，不是 SDK 的依赖。

| 入口 | 当前能做什么 | 不能据此做什么 |
| --- | --- | --- |
| [createLibrary](src/usecases/library.ts) + [connectRemoteLibrary](src/adapters/remote/library.ts) | 获取当前只读绑定的已存版本和规格提示，按页读取 | 不能把已存记录当作播放地址、网盘句柄或精确选片引用 |
| [createPlayback](src/usecases/playback.ts) | 用注入的点播引擎完成预览、明确选择、任务查回及会话核对 | 目前只有[测试引擎](tests/playback.test.mjs)，不能在只读服务上发起点播 |
| [openIntentJournal](src/state/sqlite-journal.ts) | 宿主提供 SQLite 连接，持久化操作号、选择和已确认的播放目标 | 不表示服务端已受理或网盘写入成功，不代替服务端账本 |

## 只读接入

服务默认拒绝设备请求。联调时只设置独立的设备只读凭据，具体权限、轮换和网关限制见[安全边界](../../SECURITY.md#客户端只读联调)。它能浏览当前实例的**全部已保存元数据**，不适用于多资料隔离或正式的多设备配对。

宿主在初始化时提供 [DeviceGet](src/ports/http.ts)。地址和认证逻辑放在宿主网络层，页面只接收片库用例。下例中的 `authorizedGet` 接收相对于已绑定服务的路径，返回带 `status` 和 `json()` 的响应；宿主应固定可信服务地址及部署前缀，附带独立设备授权，禁用 Cookie、自动重定向和自动重试，设置请求超时与响应大小上限。

```ts
import { connectRemoteLibrary, createLibrary, type DeviceGet } from '@quark-vod/sdk';

export async function openLibrary(authorizedGet: DeviceGet) {
  const engine = await connectRemoteLibrary(authorizedGet);
  const library = createLibrary(engine);
  const first = await library.browse();
  // first.items 为已存记录；first.more 为加载下一页的函数或 null。
  // 刷新时调用 library.browse()，退出或更换绑定时调用 library.dispose()。
  return { library, first };
}
```

1. `GET /api/client/v1/capabilities` 返回版本、非凭据作用域和能力。目前只支持 `browse_saved`，不支持 `exact_choice`。服务未升级、授权失败或协议不兼容时停止，不尝试管理接口。
2. `browse()` 从 `listSaved(0)` 开始，按记录 ID 倒序读取已完成、有路径且未被替换的转存。每页最多 50 条。`more()` 优先用 `listSavedAfter(next_cursor)`，旧服务省略游标字段时沿用 `next_offset`。游标失效会报告 `invalid_cursor`，不会自动重试。调用 `browse()` 从头刷新并使旧页操作失效。各页独立读取，详见[分页契约](../../contracts/README.md#已存片库分页)。
3. `entry_ref` 仅用于区分本次绑定下的记录，不能打开媒体。`variant` 是旧版槽位，不代表实测规格。`spec` 的各项有各自的证据，未知返回 `null`，没有 HDR 标记不代表 SDR。SDK 拒绝带未知字段的响应，不解析文件名或读取上游错误正文。
4. SDK 产生的契约异常沿用错误码作为 `Error.message`，并提供 `code`、`recovery_action`、`retryable`。用 `contractError(code)` 获取[标准分类](../../contracts/v1/errors.ts)。仅安全读取可重试，不能用重试标记重发点播。

## 操作恢复

宿主用设备私有数据库实现 [DeviceDatabase](src/ports/storage.ts)：参数绑定执行 SQL，`run` 在语句提交后返回本次变更行数，`all` 返回行对象。不可用内存兜底，不与服务端状态库共用文件。

- `openIntentJournal(db)` 按作用域和操作号去重。若预留期间预览失效，且尚未调用引擎，日志会标记该操作未发出。用户在新预览中用原号再次确认同一选项时，只有一个请求能取得提交权。换项仍冲突；一旦调用过引擎，重复确认只查询原任务。
- 旧 v1 库打开时增建 `client_intent_bindings_v1`，保留原意图与未发出标记。自定义 [IntentJournal](src/ports/storage.ts) 也须实现 `bind`。同一作用域、操作号和选项首次匹配的任务锁定 `job_id`，首次就绪再锁定 `media_revision`。SQLite 用单条条件写入裁决竞争，回读确认后才提供 `open()`。旧库没有记录过的目标只能从首次有效响应开始绑定。
- 提交和查回使用相同的[任务校验](src/engine/validation.ts)。未知状态、缺失或空白的必填原因、跨状态混用字段都会在绑定前报 `invalid_response`。若 `ready` 仅缺少有效修订，仍锁定任务号并报 `target_changed`，后续不能替换任务。
- 重启后 `recentOperations()` 列出当前作用域最近 50 个操作号，已知旧号仍能用 `recover(id)` 查询。未见过任务且引擎返回空时才是 `unconfirmed`。已绑定的任务消失或换号会报 `operation_conflict`。就绪修订缺失、变化或就绪后回到处理中会报 `target_changed`。同一任务的 `preserved`、`needs_review`、`failed` 仍如实返回，均无播放操作。查询不重发写入，存储失败或日志损坏时停止恢复。
- 设备库只记录恢复所需的标识和未发出标记。凭据、播放 URL、媒体字节都不入表。
- `preview` 会替换这一个用例的旧预览。更换设备、账号或引擎时先 `dispose()`，再用新作用域组装用例。丢弃迟到结果不代表已撤销云端请求。

## 仓库根目录验证

| 命令 | 条件与覆盖 |
| --- | --- |
| `make client-test` | Node 22.13+，无需 npm 安装。覆盖只读响应校验、迟到响应、A/B 选片、SQLite 关闭重开和多连接去重 |
| `make client-typecheck` | 首次在仓库根目录执行 `npm ci`。类型检查只依赖[根工作区锁文件](../../package-lock.json) |
| `make client-integration` | Python 测试依赖 `apps/server[test]` + Node 22。逐条比对[共享样例](../../contracts/fixtures/v1/)的判定，用临时库、合成授权和 FastAPI TestClient 验证成功与错误响应。不监听端口，不访问网盘 |

根目录的 `make architecture-test` 将以上三项与 [Rust 工作区测试](../../core/README.md) 一起执行。常规 `make test` 仍只需要 Python；CI 在 Python 3.12 的仓库集成回归中额外启用跨语言检查。上述验证不证明实际播放或云端转存可用。
