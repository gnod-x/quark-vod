# 天翼云盘原生适配器

`Cloud189Drive` 使用已经登录天翼云盘网页的 Cookie，读取分享、保存精确单文件、查询批任务，并管理同一账号下的点播目录与文件。作品识别、选集、锁、持久保存意图、人工恢复和播放发布复用公共 `TransferService`。

新增驱动默认关闭。本轮仅使用合成凭据及注入 HTTP transport 验证协议和保护，尚未完成真实账号的云写、删除、OpenList 映射或设备播放验收。网页接口可能随服务端变更，账号权限、风控和授权有效期需实际核验。

## 配置与目录

在 WebUI「配置与集成 → 其他网盘 → 天翼云盘」配置，或使用 `GET /api/admin/drives`、带 revision 的 `PUT /api/admin/drives/cloud189`。密钥只写不回显；首次启用由管理员显式勾选。

| 字段 | 含义 |
| --- | --- |
| `account_id` | 登录账号的稳定 `userId`，不能填写自定义别名 |
| `root_id` | 已存在的专用点播根目录原生 ID |
| `write_mount` / `write_root` | OpenList 同一账号的写挂载和该原生根目录的完整路径 |
| `play_mount` / `play_root` | 播放挂载和同一根目录的读取路径 |
| `cookie` | 天翼网页已登录 Cookie |
| `enabled` | 默认 false，显式启用 |

环境前缀为 `VOD_DRIVE_CLOUD189_`，例如 `VOD_DRIVE_CLOUD189_COOKIE_FILE`、`VOD_DRIVE_CLOUD189_ACCOUNT_ID` 与 `VOD_DRIVE_CLOUD189_ROOT_ID`。普通环境变量优先于对应 `_FILE`，私密配置文件中的已保存值覆盖环境来源。完整字段、CAS 和备份规则见[多网盘公共流程](../domains/multi-drive.md)。

OpenList 必须挂载同一真实账号，`root_id` 与两个点播路径必须指向同一目录。适配器从配置根目录开始枚举，只对已核验的目录树发起文件操作；不会自动选择其他账号或全盘根目录。`/api/admin/drives/cloud189/test` 只核验账号与原生目录，不检查实际 OpenList 播放映射，也不写媒体。

每次认证通过 `GET /v2/getLoginedInfos.action` 读取 `userId`，与 `account_id` 比对。Cookie 改成另一账号、缺少身份或请求异常时停止，不凭配置声明放行。驱动不登录、不解验证码、不获取或自动续期真实 Cookie。

## 固定接口

请求仅发往编译白名单内的 `https://cloud.189.cn`，禁止重定向和自动重试云写。Cookie 不发送至分享 URL 指定的任意外部站点。

| 操作 | 接口与关键字段 |
| --- | --- |
| 账号核验 | `GET /v2/getLoginedInfos.action`，读取 `userId` |
| 分享资料 | `GET /api/open/share/getShareInfoByCodeV2.action`，`shareCode` |
| 访问码校验 | `GET /api/open/share/checkAccessCode.action`，`shareCode/accessCode` |
| 分享目录 | `GET /api/open/share/listShareDir.action`，原生 `shareId/fileId/shareMode/accessCode` |
| 自有目录 | `GET /api/open/file/listFiles.action`，`folderId` |
| 创建目录 | `POST /api/open/file/createFolder.action`，`parentFolderId/folderName` |
| 空间 | `GET /api/portal/getUserSizeInfo.action`，读取 `cloudCapacityInfo` |
| 精确分享保存 | `POST /api/open/batch/createBatchTask.action`，`type=SHARE_SAVE`、一个 `taskInfos` 条目、`targetFolderId/shareId` |
| 原批任务 | `POST /api/open/batch/checkBatchTask.action`，`type/taskId` |
| 重命名 | `POST /api/open/file/renameFile.action`，`fileId/destFileName` |
| 精确删除 | `POST /api/open/batch/createBatchTask.action`，`type=DELETE`、一个精确文件条目 |

`shareCode` 是链接代码，提交保存使用接口返回的原生 `shareId`，二者不能混用。文件按原生 ID、名称、大小和明确的目录类型归一化；可用 MD5 随身份一起核对。访问码和分享会话只保存在内存，不进入规范 URL、缓存明文或诊断。

目录按 `pageNum/pageSize=100` 枚举，最多 50 页。响应必须包含 `fileListAO.fileList`、`folderList` 和与当前页条目数一致的 `count`，短页才结束；重复 ID、数量矛盾、结构缺失、超过预算或网络错误均保持未确认，不能解释为空目录或文件已丢失。

## 精确保存和恢复

分享目录中的每个文件记录原父目录。`prepare_save` 和实际提交前都会重新枚举该父目录，核对原生 ID、名称、大小、文件类型及可用 MD5；单文件分享重新请求原分享资料。文件替换、改名、大小变化、转为目录或同名身份不唯一都停止，不以相同名称的另一个 ID 代替。

保存只提交一个 `taskInfos` 文件条目，不接收整包。成功返回的原生任务 ID 包装为 `cloud189:SHARE_SAVE:<id>`，由公共状态机持久化；缺少 ID 仍可能已经受理，抛出 `TransferNotReady` 并保留 intent，后续不重发保存。

任务状态为 1 或 3 时有界等待；状态 4 还必须同时返回明确、合法且为零的 `failedCount` 才结束等待，正数是明确失败。缺失、布尔、负数或无法解释的计数，以及冲突/未知状态都保持 unknown，保留原记录。批任务完成之后仍须完整回读精确目标文件；这一步不能由任务状态替代。

重命名前复核原父目录、文件 ID 和旧名称，拒绝已有同名目标，操作后回读。删除只对受公共路径/owner/保护核验的单个叶子提交 `DELETE` 批任务，等待原任务并完整回读，确认精确 ID 消失后才返回成功。不遍历或清空回收站。

播放由 OpenList 同账号读挂载和公共 `/play`、Range 代理承担，不增加私有下载解析器。跨盘换源仍拒绝，账号/根目录变更不能接管旧任务；私密 owner sidecar 必须与状态库一同保留。

## 协议依据与验证

协议字段和端点参考 [cloud189-auto-save](https://github.com/1307super/cloud189-auto-save/tree/b5f47ef7571c79c9cb98119f303719d69225aef2)，固定 commit `b5f47ef7571c79c9cb98119f303719d69225aef2`。仅核对线协议事实，本仓库独立实现，不引入其运行代码或依赖；未将这些网页端点标为稳定官方授权 SDK。

`apps/server/tests/test_cloud189_baidu_drives.py` 使用合成 transport，覆盖账号不符零云写、完整分页、原生分享身份、保存前源文件变化/同名拒绝、原父目录复核、单文件分享重查、未知提交不重发、缺任务计数保留、容量、重命名和删除回读。

```sh
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m unittest discover -s tests -p test_cloud189_baidu_drives.py
```

离线 fixture 不证明真实账号授权、云保存或播放器可用；最终集成验证由整批验收记录归档。
