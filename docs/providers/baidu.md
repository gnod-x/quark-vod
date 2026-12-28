# 百度网盘原生适配器

`BaiduDrive` 使用已登录百度网盘网页的 Cookie，读取分享、按精确 fs_id 保存单文件，并查询任务、管理点播目录和清理精确文件。作品身份、选集、持久 intent、恢复和发布全部复用公共 `TransferService`。

新增驱动默认关闭。本轮仅使用合成凭据及注入 HTTP transport 验证协议与保护，尚无真实账号云写、删除、OpenList 映射或设备播放验收。百度网页接口与风控可能变化；遇到验证码、授权失效或无法确认的响应时停止，由管理员处理。

## 配置与原生路径

通过 WebUI「配置与集成 → 其他网盘 → 百度网盘」，或 `GET /api/admin/drives` 与带 revision 的 `PUT /api/admin/drives/baidu` 配置。密码/Cookie 只写不回显，新值提交后清空输入；启用必须显式选择。

| 字段 | 含义 |
| --- | --- |
| `account_id` | 当前登录账号的数字 `uk`，不是昵称或自定义别名 |
| `root_id` | 百度网盘内已经存在的专用绝对目录，例如 `/点播` |
| `write_mount` / `write_root` | OpenList 同一账号的写挂载和点播目录，如 `/百度网盘`、`/百度网盘/点播` |
| `play_mount` / `play_root` | 读取同一目录的播放挂载及完整路径 |
| `cookie` | 当前百度网页登录 Cookie |
| `enabled` | 默认 false，显式启用 |

百度 `root_id` 使用**原生绝对路径**，不填写数字 fs_id，也不填写 OpenList 挂载名。使用专用点播目录，不把全盘根目录交给服务。目录路径不得包含 `..`、`.`、重复斜杠、反斜杠或 NUL。

环境前缀为 `VOD_DRIVE_BAIDU_`，例如 `VOD_DRIVE_BAIDU_COOKIE_FILE`、`VOD_DRIVE_BAIDU_ROOT_ID=/点播`。除 `ENABLED` 外的字符串字段支持对应 `_FILE`。普通变量即使为空也优先于文件，私密已保存值覆盖环境回退。操作 `bdstoken` 由登录账号接口动态取得，无需手工配置；仅填写该 token 不能代替 Cookie。完整 CAS、清除凭据和备份规则见[多网盘公共流程](../domains/multi-drive.md)。

OpenList 原生挂载必须使用同一真实账号，`root_id`、`write_root` 与 `play_root` 必须指向同一目录。只读检测核验登录账号与原生目录，不会证明 OpenList 映射或播放器已经可用。

## 账号与分享会话

每次认证调用 `/api/gettemplatevariable`，请求 `uk` 和 `bdstoken`，核对返回的真实 `uk` 与配置 `account_id` 一致。缺身份、账号不符或操作令牌无效时停止。Cookie 不自动登录或续期，不执行验证码求解。

支持规范的 `/s/1…` 分享。带提取码时先调用 `/share/verify`，将返回的 `randsk` 作为该分享独立的 `BDCLND` Cookie；基础 Cookie 中已有 `BDCLND` 会被剔除，避免两个分享串用。原 Cookie 配置保持不变，分享 Cookie 只在该内存 session 中使用。

分享 HTML 仅通过 JSON 解码读取 `yunData.setData(...)` 或 `locals.mset(...)` 的数据，不执行 JavaScript、eval 或外部下载工具。原生 `shareid` 和分享者 `uk` 必须由页面数据确认；完整根目录再走分页 API，不能把 HTML 首屏文件列表当作完整枚举。

## 固定接口和身份

请求仅发送至编译白名单的 `https://pan.baidu.com`，不随用户 URL 访问任意站点，不跟随重定向，不自动重试云写。

| 操作 | 接口与关键字段 |
| --- | --- |
| 账号/操作令牌 | `GET /api/gettemplatevariable`，请求 `uk/bdstoken` |
| 提取码 | `POST /share/verify`，`surl` 与表单 `pwd/vcode/vcode_str` |
| 分享目录 | `GET /share/list`，原生 `uk/shareid`，根目录 `root=1` 或子目录 `dir` |
| 自有目录 | `GET /api/list`，原生 `dir` 与已核验 `bdstoken` |
| 创建目录 | `POST /api/create`，表单 `path/isdir=1/block_list=[]` |
| 容量 | `GET /api/quota`，核对 `total/used` |
| 精确保存 | `POST /share/transfer`，原生 `shareid/from`、`async=1/ondup=fail`，表单单元素 `fsidlist` 与目标 `path` |
| 原保存任务 | `GET /share/taskquery`，原 `taskid/bdstoken` |
| 重命名/精确删除 | `POST /api/filemanager`，`opera=rename/delete`、`async=0/ondup=fail`，精确原生 `filelist` |

分享中的文件身份使用原生数字 `fs_id`；自有目录采用原生绝对路径作为目录 ID，文件仍用 fs_id。条目必须有合法类型，`server_filename` 必须等于 `path` 的末段；自有目录和分享子目录的条目还须属于本次请求的原父路径。不能用相同名称替代原文件 ID。

分页每页最多 100 项、最多 50 页。短页且 `has_more` 未指示后续页才结束；缺失 list、重复 ID、矛盾的分页状态、过早空页、越界路径或网络异常均保持未确认，不解释为文件不存在。

## 保存、未知结果与精确删除

分享文件记录原父目录及原生路径。`prepare_save` 和实际提交前都重新枚举原父目录（根对象重读分享根列表），核对 fs_id、名称、大小、文件类型与原生路径；文件移动、替换、改名、大小变化和同名身份不唯一都拒绝。

保存目标必须是配置原生根目录的一个直接 `vod_…` 子槽位。适配器先排除路径穿越、多级目录和非规范路径，再通过公共 `folder_id` 将 OpenList 虚拟槽位回映射，确认实际原生目标一致；不能仅凭字符串前缀允许写入。只提交所选的一个 fs_id，`ondup=fail` 禁止自动改名或覆盖兜底。

服务端返回任务 ID 时包装为 `baidu:share:<id>`，由公共状态机持久化并只查询原任务。`success` 后仍须核验精确目标；`failed` 是明确失败，`running/pending` 有界等待，其余状态或超时保留 intent。缺任务 ID 也可能已经保存，继续通过公共流程检查原目标，不能重新提交；单文件详情出现错误也不能当作已确认未受理。

重命名先完整重读记录的原父目录，核对 fs_id 和原生路径；删除只接受公共层保护下点播槽位中的精确叶子。文件管理操作要求同步结果，转为异步或单文件错误时保持未确认。操作后完整回读：重命名检查原 ID/新名称，删除确认精确 ID 消失。不遍历或清空回收站。

播放使用 OpenList 同账号读挂载和公共稳定入口/Range 代理，不调用外部下载解析服务。跨盘换源仍拒绝；更换账号、根目录或挂载后不能自动接管旧任务，必须保留对应 owner sidecar 与状态库。

## 协议依据与验证

请求字段和响应结构参考 [BaiduPCS-Py](https://github.com/PeterDing/BaiduPCS-Py/tree/e81e9b65c4b35fc8f7f2993a81e25e0bc24608db)，固定 commit `e81e9b65c4b35fc8f7f2993a81e25e0bc24608db`。仅核对线协议事实，本仓库独立编写，不引入该项目的运行代码或依赖，不把网页协议标为百度官方开放平台授权接口。

`apps/server/tests/test_cloud189_baidu_drives.py` 使用合成 transport，覆盖真实账号不符时零云写、JSON 数据解析、提取码 Cookie 隔离、完整分页、源文件变化/同名拒绝、原父目录复核、目标槽位路径穿越和错误映射拒绝、单 fs_id 提交、未知任务不重发、容量、重命名及删除回读。

```sh
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -B -m unittest discover -s tests -p test_cloud189_baidu_drives.py
```

fixture 通过不代表真实百度授权、云保存、OpenList 或设备播放验收；最终集成结果由整批验收记录归档。
