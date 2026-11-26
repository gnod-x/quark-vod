# 手动阶段、人员治理与任务协议

本模块是 Web 工作台的受控适配层；同仓发布、同源 API、共用独立 worker。
打开页面、生成预览、按一次按钮均不会创建时间表或开启夜间任务。
旧 auto_sync 已退休，不接受手动入队或重新启用。默认任务开关保持关闭。

## 任务队列与人工执行

现有九任务与新工作台操作共用 automation-runs.json、单 scheduler owner 和两个执行槽。
历史最多 32 条，排队最多 16 项；终态历史淘汰时同步移除对应 payload/events 文件。
业务 SQLite schema 保持 3，不对 Jellyfin 数据库写入。

旧任务 POST /api/admin/automation/tasks/{id}/run 仍默认 dry_run:true。
新增明确 manual_run:true 时，允许任务的定时 enabled:false 状态下执行一次；
它不保存设置或修改总调度开关，原有 AI/Jellyfin/维护等保护仍有效。
省略 manual_run 的旧客户端仍保留“单任务禁用则拒绝”语义。
dry_run 是排队演练，完全不启动业务子进程；preview 是真实只读业务预检，两者不能互相替代。

工作台 run 只接受服务端保存的预览。runner 另核验 operation_spec 固定目录、
scope、revision、预览 ID 和幂等键。重复同一幂等键/内容返回同一运行；
同键不同内容返回 409。操作参数保存在 0600 原子私密 payload 中；
运行列表不公开文件路径、冻结参数或配置快照。
工作台配置在操作入队时冻结，非密钥订阅/集成设置在子进程启动时冻结；
旧任务原有启动时 AI 设置快照语义保持兼容。

操作 scope 为作品 work_key（可带 season/episode）或明确标记为全局的
精确对象 {"kind":"global"}。同作品操作互斥；全局操作与所有工作台操作互斥。
全部仍须通过原有 library/work 锁与保护，不能替代原业务锁。

## 观察与取消

以下接口均复用管理 Bearer 鉴权：

- GET /api/admin/automation/runs/{id}：run、result、progress、cancellable、cancel_requested 和事件摘要。
- GET /api/admin/automation/runs/{id}/events?after=0：events、next_cursor、truncated。after 为包含下标，下轮传 next_cursor。
- POST /api/admin/automation/runs/{id}/cancel，JSON {}。

排队任务可取消。原有运行中全库任务拒绝网页强制取消，返回 automation_cancel_unsafe。
声明支持安全取消的操作只写 cancel_requested，执行引擎在安全条目边界合作结束；
不因点击取消而向云写进程发送终止信号。已经发出的 API 请求可先完成确认。
超时、worker 退出与旧 owner 恢复继续沿用 PID identity、boot/namespace、
进程组回收及“存活写进程不释放”的原保护。

结构化子进程事件采用固定 QV_EVENT_1 帧、最大 8 KiB 行。
未带协议帧的 stdout/stderr 只计字节后丢弃；不能作为网页日志返回。
事件仅保留状态、阶段、消息、数值计数/进度及结果等白名单字段，
并脱敏 URL、绝对路径、凭据模式和长 token。每项最多 96 条事件、约 48 KiB，
原子私密保存；轮询发生历史截断时有明确 truncated 标记。
不满足结构化结果协议的执行不能记为成功。
退出状态包括 complete、partial、busy、failed、cancelled、unknown；
unknown 表示写入响应未确认，不能视为成功或安全重试。

## 夜间引擎单阶段

固定操作及 feature_id：

| 操作 | 功能 |
| --- | --- |
| night_plot | AI 剧情、看点和标签 |
| night_people | AI 演职员百科 |
| night_subtitle_ai | AI 字幕广告复核 |
| night_artwork | 缺失海报和分集图片 |
| night_playback_selfheal | 昨日播放异常与失效源自愈 |
| night_source_audit | 精确文件源审计和锁源巡检 |

这些操作只调用原引擎的对应阶段，不调用整个 main 或另建一套阶段实现。
复用 ai_night_worker.lock、每条目处理检查点、明确模型配置、观影避让、
原子文本替换、原始源身份/保存意图保护和运行预算。
参数 max_items 为 1–200，默认 50；这是检查点/完成项目的边界预算，
达到预算会返回 partial，未处理条目留给后续显式执行。
源巡检还保留自身固定枚举上限与时间预算。
变更计数仅统计包装层确认的本地原子替换、图片写入或已接受 API 写入，
不是“全库已完成”或“客户端播放成功”的证明。

执行必须显式配置 VOD_WEB_NIGHT_STAGE_ENABLED=1，并满足原
VOD_MAINTENANCE_ENABLED、VOD_JELLYFIN_ENABLED、保护数据库及凭据。
AI 阶段还要求共享 AI 设置启用、模型和显式 AI 密钥。
预检仅扫描有界目录身份与配置存在性，不发 AI 探针、不修改文件。
目录符号链接、特殊文件、超出 20000 条目的清单或预览后身份变化均拒绝执行。
执行期间持有维护 lease，再由原阶段安全写入。

## 人员与头像

所有人员写入固定走配置中的 Jellyfin2 API。不会跟随传统 Jellyfin URL，
不会调用 people_manager.run，也不会直接更新 Jellyfin SQL 或删除头像文件。

- people_inspect：只读检查当前有界影视批次的 People 角色与未确认写入收据。
- people_governance：仅移除 API Type 明确为 Writer/Producer/Creator 的映射。
  Actor/GuestStar/Director 和缺少/未知 Type 的条目全部保留，不按姓名猜测删除。
- people_avatar_recover：枚举缺少 Primary ImageTags 的人物，提交该人物的局部刷新。
  可选 person_id 必须出现在当前服务端缺失人物预览中，不接受路径或任意命令。

人员操作参数 limit 为 1–100（默认 50），start_index 为 0–100000（默认 0）。
用户通过明确 start_index 选择下一批；预览提示未覆盖的其余条目。
头像操作另支持 person_id（当前批次预览返回的 ID）。
提交头像刷新仅证明 Jellyfin 接受请求，结果消息明确要求核验实际头像，
不声称图片已经下载或客户端已经显示。

人员写入默认关闭，必须配置 VOD_WEB_PEOPLE_WRITE_ENABLED=1，
再满足维护 lease、Jellyfin2 集成与凭据、服务端枚举身份及冻结内容校验。
预览及执行前重新校验对象，变更前持久化请求收据，治理后重读 People 确认结果。
403 等明确拒绝返回 partial，响应丢失保留 unknown，不再提交同类后续写入。

## 精确未引用 Person 实体注销

people_orphan_entities 补齐原孤儿人物实体清理的受控 Web 入口。
默认 VOD_WEB_PEOPLE_CLEANUP_ENABLED=0；关闭时不枚举数据库或 API。
启用后仍要求维护/Jellyfin2 保护、凭据、RefreshLibrary明确Idle且最后Completed和预览冻结。
它不会删除磁盘头像，也不按相似姓名或客户端提交的 ID 猜测实体。

只读数据库必须完整读取 Peoples 与 PeopleBaseItemMap 活跃人名以及明确 Person 类型的
BaseItems，最多 20000 项；至少 100 个有效活跃姓名。Jellyfin2 /Persons 必须完整、
稳定分页（每页100，最多20000、预览枚举45秒预算），至少100个活跃人名
同时被 API 与数据库确认。空页、数量变化、重复ID、未知姓名或样本不足均停止。
候选限于数据库与 API ID/Name/Type 精确一致、且姓名没有任何媒体引用的人物。
参数 limit 为1–100，默认50；只处理冻结候选批次，余量明确记为partial。

每个 DELETE 前再次核验完整引用摘要、数据库实体和 API Type/Name；
提交前持久化 unknown 收据。即使 DELETE 返回204，也必须再 GET 得到明确404才确认；
仍可读取、响应丢失或身份不明保持unknown并阻止重发。新增媒体引用立即停止注销。
未知类型/姓名保守保留，不创建虚假的“清理成功”记录。

## 只读核验人员写收据

people_reconcile 允许在维护/人员写入开关关闭或仍有unknown时执行只读恢复核验，
只读取服务端收据与Jellyfin2 GET，不重新发送POST/DELETE。传输拒绝所有HTTP重定向，
不将鉴权转发给其他地址或旧实例。
孤儿实体必须明确404才确认；角色治理必须精确People投影哈希相等；
头像必须返回匹配Person ID、明确Person类型且已有非空字符串Primary ImageTags；
格式异常或其他对象的响应保留unknown。
无法确认或原夜阶段缺少可证明投影的收据保持unknown并返回partial；
不会因为点击“核验”而放行重复写入。收据核验本身不更改Jellyfin内容。

## 未确认写入与验证边界

收据文件为私密原子 workbench-people-receipts.json，最多保留 128 条，
包含操作、受控 Item ID/相对 API 路径、请求哈希和状态，不包含凭据或 API body。
发出 Jellyfin metadata POST 前写 unknown，收到明确响应后才改为
accepted/confirmed/rejected。夜间独立阶段也用同一收据保护，不因原引擎
捕获异常而丢失未知结果。unknown 优先于 cancelled，后续写操作预览不可执行；
people_inspect 仍允许只读诊断。不得靠删除收据、重启 worker 或复用幂等键
自动重试未知写入；须按真实远端状态进行明确运维核验。

离线回归使用临时目录、合成 token、替代网络和固定 API DTO，
覆盖鉴权、幂等冲突、队列/并发上限、取消、历史/事件边界、
跨进程可见性、恢复身份、真实只读预检、API 403、未知响应和现有 night 锁冲突。
这些测试不证明生产 AI、媒体播放或头像下载已通过验收。
