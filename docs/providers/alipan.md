# 阿里云盘原生适配器

`AlipanDrive` 使用阿里云盘原生账号接口，完成分享目录读取、保存前精确文件复核、单文件转存、异步任务查询，以及自己网盘中的目录、重命名和精确文件清理。作品身份、持久保存意图、未知结果恢复和播放入口仍由公共 `TransferService` 管理。

本实现依据下列固定版本的协议事实独立编写。阿里云盘消费级原生接口没有稳定性承诺；源码协议测试通过不代表真实账号、官方风控、当前会员权限或实际播放已验收。没有配置任何真实账号进行本轮云写。

## 配置与账号边界

除公共的 `enabled`、`account_id`、`root_id`、`write_mount`、`write_root`、`play_mount` 和 `play_root` 外，需要：

| 字段 | 含义 |
| --- | --- |
| `refresh_token` | 用户明确配置的阿里云盘原生 refresh token；不能替换成 Open OAuth token |
| `drive_id` | 该账号的阿里内部盘 ID，与 provider 标识 `alipan` 不同 |
| `device_id` | 可选设备 ID；缺省时为本进程内该凭据代次生成随机 ID |
| `app_id` | 可选原生客户端应用标识；缺省使用已核实协议中的公开应用 ID，不涉及应用密钥 |

`root_id` 必须对应已经存在的点播根目录及其 OpenList 挂载路径。适配器不会自动选择或创建另一个云盘根目录。原生文件 ID、分享 ID 和异步任务 ID 都作为不含斜杠的 opaque ID 使用。

`is_ready()` 仅检查配置是否齐全；真正执行时先交换原生 token，再调用 `/v2/user/get`，核对接口返回的 `user_id` 与显式 `account_id` 完全相同。不同账号、缺失身份或 token 响应与用户响应互相矛盾时，不创建设备会话、不保存文件。云写前复用同一已核验身份。

access token、设备私钥、设备签名和分享 token 仅保存在进程内存，不回显或写入文件。正式配置中的 refresh token 通过私密设置保存；仅从配置创建的实例（构造时未显式传入 settings）会在真实身份核验后调用 `drive_settings.rotate_secret("alipan", "refresh_token", old, new)`。该钩子只在私密配置文件仍保存同一旧值时原子替换，不覆盖用户刚更新的凭据，不增加公共 revision，也不破坏浏览器中的未保存草稿。显式传入 settings 的 fixture/调用方不触发凭据落盘。

进程内最多保留 32 个认证缓存条目，按账号、内部盘、显式 refresh 凭据代次、应用和设备标识摘要隔离。同一次轮换的新旧 token 摘要映射至同一认证会话，因此配置 factory 读到新值后继续复用已核验身份和设备状态。不同账号或运维另换凭据不会误用旧会话。私密 CAS 写入异常时停止本次操作，保留已经颁发的内存 token，后续核验可重试保存，不重新交换旧 token。

存活的 API/worker 实例会在每次操作前重读有效配置，只接收同一账号、内部盘、根目录、挂载、应用和设备配置中的 refresh-token 变化；这让另一个进程成功持久化的新值可被现有 worker 接续。其它配置变化继续中止旧实例。重启后从私密文件读取最后成功 CAS 的值，设备密钥重新在内存建立。CAS 保护配置覆盖，不保证上游允许多个进程同时交换同一旧 token；该场景的上游授权策略仍须真实账号验收。

仅由环境变量或外部 secret file 提供、尚未存入应用私密配置的 refresh token 属于只读凭据来源，CAS 返回 false，不会为其创建配置文件。该实例仍在进程内使用轮换结果，但运维者需要更新对应环境/secret file 并重启有关进程，保证重启后可续期。不得把认证响应、新旧 token 或设备私钥写进诊断、日志和验收报告。

## 设备会话与签名

原生接口使用 `X-Device-Id` 和 `X-Signature`，与 Open OAuth API 分开：

1. 原生 token 交换并核对真实用户身份。
2. 在内存生成 secp256k1 私钥；公钥编码为 64 字节 `X || Y`。
3. 对 `app_id:device_id:user_id:0` 的 SHA-256 生成标准 ECDSA 签名。
4. 线上签名编码为 `r[32] || low-S[32] || recovery-id[1]`，low-S 调整同步反转 recovery-id 的奇偶位。
5. 调用 `/users/v1/users/device/create_session` 注册公钥与 nonce 0，再执行对应原生操作。

椭圆曲线密钥及随机 nonce 点由 `cryptography`/OpenSSL 处理。没有外部签名服务器、第三方 token 中转或从第三方代码派生的私钥。设备状态过期或签名被明确拒绝后，下次操作重新建立会话；本次文件操作不会自动重放。

## 固定接口与恢复语义

请求只能到编译时登记的 HTTPS 主机：`api.alipan.com`、`auth.alipan.com`、`api.aliyundrive.com`。公共 HTTP 层不跟随重定向，不自动重试云写。

| 操作 | 已核实的端点 |
| --- | --- |
| 原生 token 交换 | `auth.alipan.com/v2/account/token` |
| 真实账号核验 | `api.alipan.com/v2/user/get` |
| 设备注册 | `api.alipan.com/users/v1/users/device/create_session` |
| 分享 token | `api.alipan.com/v2/share_link/get_share_token` |
| 分享目录 | `api.alipan.com/adrive/v3/file/list`，发送 `X-Share-Token` |
| 自己网盘目录 | `api.alipan.com/v2/file/list` |
| 精确单文件分享保存 | `api.alipan.com/adrive/v2/batch`，仅一个 `POST /file/copy` 子请求 |
| 原任务查询 | `api.alipan.com/v2/async_task/get` |
| 容量核验 | `api.aliyundrive.com/adrive/v1/user/driveCapacityDetails` |
| 创建目录 | `api.alipan.com/adrive/v2/file/createWithFolders` |
| 精确重命名 | `api.alipan.com/v3/file/update` |
| 精确叶子清理 | `api.alipan.com/v2/recyclebin/trash` |

目录分页必须有合法的 `items` 和显式 `next_marker`；只有空 marker 才证明完整。重复对象、重复 marker、未前进、结构损坏、超过 50 页或 10000 项都保持未确认，不当作空目录。条目中的显式内部盘或分享归属不一致时拒绝。

保存前重新取得当前分享 token，在所选文件的原父目录内核对相同 `file_id`、文件名、类型和大小。文件已改变、被限制或不是单个文件时停止。实际 copy 只携带该 `file_id`、原 `share_id`、目标 `to_drive_id` 和精确 `to_parent_file_id`，并设置 `auto_rename=false`；不转存整个分享包，不通过自动改名绕过同名冲突。

只有与请求文件 ID 对应的单个成功响应、正确目标盘及合法保存文件 ID，才认为提交已被接受。`async_task_id` 原样交给公共状态机持久化；之后只轮询原任务：

- `Succeed` 且没有被限制文件：任务成功，仍需公共层核对实际目标文件和播放。
- `Failed`：明确任务失败。
- `Running`、任务丢失、未知状态、响应身份不一致或超时：保留原意图，不再次 copy。

接口明确返回鉴权、参数、配额等已知拒绝时使用 `SaveRejected`；网络异常、内部服务错误或无法解释的响应使用 `TransferNotReady`。不能把 `InternalError` 当成未提交证明。

清理只对公共层已经确认的点播槽位单个叶子操作，删除前再次核对父目录和文件 ID，操作后完整枚举确认该 ID 已消失。只移入回收站，不清空或遍历回收站。目录、重复对象及无法确认的删除保持未完成。

## 协议证据与许可边界

下列源码仅用于核实接口路径、字段和线协议，没有复制 GPL/AGPL 实现进项目：

- [OpenList AliyunDrive driver](https://github.com/OpenListTeam/OpenList/blob/b3061d87af4a3d1c0cf35f93f1634cd5e5c55f12/drivers/aliyundrive/driver.go) 与 [native auth/device protocol](https://github.com/OpenListTeam/OpenList/blob/b3061d87af4a3d1c0cf35f93f1634cd5e5c55f12/drivers/aliyundrive/util.go)，commit `b3061d87af4a3d1c0cf35f93f1634cd5e5c55f12`，AGPL-3.0：真实用户检查、设备会话、签名消息、目录/创建/重命名/清理与容量端点。
- [OpenList share reader](https://github.com/OpenListTeam/OpenList/blob/b3061d87af4a3d1c0cf35f93f1634cd5e5c55f12/drivers/aliyundrive_share/util.go)，同一 commit：分享 token 与当前 `adrive/v3/file/list` 的 marker 协议。
- [小白羊分享协议记录](https://github.com/gaozhangmin/aliyunpan/blob/1925787b304551fa147cb80873dd2d776e704ba2/adrive%20sdk/share.md) 与 [分享保存请求字段](https://github.com/gaozhangmin/aliyunpan/blob/1925787b304551fa147cb80873dd2d776e704ba2/tauri-app/src/vendor/electron-files/upstream/aliapi__share.ts.source)，commit `1925787b304551fa147cb80873dd2d776e704ba2`，GPL-3.0：分享 copy 的 batch 字段、原任务查询及 Running/Succeed 响应。
- [aliyun 官方 PDS SDK CopyFileRequest](https://github.com/aliyun/alibabacloud-pds-sdk/blob/6a908f186154de94a3167f991bf6d8631a2e4ce0/pds/java/src/main/java/com/aliyun/pds/client/models/CopyFileRequest.java)、[GetAsyncTaskResponse](https://github.com/aliyun/alibabacloud-pds-sdk/blob/6a908f186154de94a3167f991bf6d8631a2e4ce0/pds/java/src/main/java/com/aliyun/pds/client/models/GetAsyncTaskResponse.java) 与 [Client](https://github.com/aliyun/alibabacloud-pds-sdk/blob/6a908f186154de94a3167f991bf6d8631a2e4ce0/pds/java/src/main/java/com/aliyun/pds/client/Client.java)，commit `6a908f186154de94a3167f991bf6d8631a2e4ce0`，Apache-2.0：交叉核实 copy 的 share/to-drive/to-parent/auto-rename 字段及异步任务身份、状态和受限文件计数。PDS SDK 的存在不等于消费级阿里 Open OAuth 提供分享保存能力。
- [dustinxie/ecc wire signature encoding](https://github.com/dustinxie/ecc/blob/959544187564c8650a5cdd3fc8ac4eb753d6f99a/ecdsa.go)，commit `959544187564c8650a5cdd3fc8ac4eb753d6f99a`，MIT：核实原生客户端所用 `r || s || recovery-id` 及 low-S 的编码约定。实现使用独立的 Python/cryptography 代码，未引入该 Go 库。

## 本轮验证

在 one 使用注入式协议 transport 运行：

```sh
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m unittest -v tests.test_alipan_drive
```

30 项通过，覆盖真实身份不符拒绝、密码/会话保护、设备签名的独立 cryptography 验签、工厂间新旧 token 代次复用、配置 CAS 轮换钩子、环境/竞争 CAS 拒绝覆盖、真实私密文件轮换与缓存清空后的重启接续、revision/0600 保持、持久化异常与存活 worker 接续、账号/根/设备变化拒绝、完整分页、保存前原文件复核、单文件保存字段、异步任务恢复、不明提交和内部服务错误保留、容量及精确文件清理。测试只使用合成 token、内存目录和固定 JSON，不访问真实账号。共享状态机、打包与真实账号的最终验收由整批集成验证记录，不能用本文件的通过代替。
