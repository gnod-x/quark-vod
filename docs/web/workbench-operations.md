# 作品维护、字幕与图片清理 Web 契约

本文件描述 `workbench_api/library/operations/media/metadata` 的实际实现，配套人工全库阶段见 `workbench-manual-stages.md`。所有写操作都使用管理员 Bearer，预检与执行分离；预检不调用 AI、不保存/删除云文件、不启动调度。`GET /api/admin/workbench/features` 的每个能力和操作都返回稳定依赖标识及无密钥的配置说明；能力字段 `available` 表示代码有适配实现，`enabled` 表示当前开关状态，`status` 和 `reason` 表示当前配置/执行门槛。依赖清单描述需要的集成，不做网络健康探测；实际可执行性仍以 `preview.executable` 为准。关闭或未配置的功能也能读取预检原因。

作品列表在只读 WAL-aware SQLite 中按分类/标题/版本分组和筛选，分批读取作品身份；精确 work key 先定位分组，再按登记字段查询该作品。全库映射超过 20,000 条不再使列表和已知 key 整体失效，也不静默截断全库；原 key 哈希保持兼容。列表仍最多返回 200 个作品、总数为匹配分组数，单作品读取上限 20,000 条、单维护范围最多 500 条，路径/年份/版本/符号链接核验保持严格。任务标题投影与日历回填读取分组，日历仍保留 500 季检查预算。

## 已实现操作矩阵

| operation_id | 作用范围 | 真实行为 | 外部依赖与默认状态 |
|---|---|---|---|
| `work_audit` | 作品/季/单集 | 映射与普通文件检查；NFO格式、季集、剧情/标签、字幕/图片计数；STRM入口状态；报告预取保护策略 | 只读；无需打开维护开关，不请求媒体URL或Jellyfin会话 |
| `nfo_identity` | 作品/季/单集 | 以已核实STRM映射校准现有episode NFO季集；保留剧情/演职员等其他节点，展示字段前后值 | 默认维护写关闭；不猜TMDB，不新建缺失NFO，不覆盖未知XML根 |
| `subtitle_clean` | 作品/季/单集 | 复用权威高置信度广告规则；SRT/VTT只清对白并保留时间轴，ASS/SSA保留事件结构 | 不走AI分支；预检列明变更行和脱敏对白摘要，单文件最多200条并给截断标志 |
| `subtitle_convert` | 作品/季/单集 | ASS/SSA生成同名SRT侧车，不覆盖已有SRT | 仅时间轴和文字；样式、矢量绘图不进入SRT；不会删除ASS |
| `subtitle_extract` | 单集 | 精确STRM->配置OpenList源->显式宿主只读挂载，复用既有EBML/Cues解析和字幕组装；受界限精确Range读 | `VOD_WORKBENCH_MKV_ENABLED=1`才启用；默认关；不执行原引擎生成的curl配置，不扫描media树 |
| `skip_rule` | 作品/季/单集 | 官方Jellyfin只读DB精确Path->ID；API核对季集、时长、已有片段；通过Intro Skipper API写入并确认 | `INTRO_SKIPPER_WRITE_ENABLED=1`才启用；默认关；不直接写Jellyfin数据库或观看状态 |
| `skip_aniskip` | 单季/单集 | 管理员确认此季MAL编号；固定AniSkip源有界只读查询，冻结片段，再走相同插件写入保护 | 额外需要 `VOD_WORKBENCH_ANISKIP_ENABLED=1`，默认关；不猜标题或跨季映射 |
| `calendar_backfill` | 全库，单次最多20季 | 从现有已核实STRM和tvshow.nfo精确TMDB身份，只读官方API冻结播出信息；SQLite事务仅INSERT缺失日历，冲突DO NOTHING | 需TMDB显式凭据；不依赖维护写开关；is_user_watching=0，不pin、不预热、不触发chase；保留既有订阅/日历 |
| `metadata_orphan_cleanup` | 全库metadata/library | 复用现有完整引用审计；冻结精确候选及内容/身份/属性；每次删除前重核引用与扫描状态；只删预检候选 | `VOD_WORKBENCH_METADATA_CLEANUP_ENABLED=1`，默认关；至少100个引用样本、显式library/People外部根、RefreshLibrary Completed+Idle |

图片清理只删除显式 `JELLYFIN_METADATA_LIBRARY_DIR` 内不被引用的文件。`People` 等命名空间由 `JELLYFIN_METADATA_EXTERNAL_ROOTS` 明确映射、核验外部引用，**不会删除People磁盘目录、Person实体或缩略图缓存**。人物API治理有独立操作；不能把人物API治理与People文件清理混为一项。缺失图片补全和AI内容增强由明确的全库阶段提供，不能将只读审计结果称为已补图。

## 身份和范围

浏览器只能提交服务端作品 `work_key`，不能提交文件路径、媒体URL或命令。key由分类、含年份作品名、版本组成；映射必须严格匹配 `CINEMA2_DIR` 下现有约定STRM路径。每个根/目录组件和文件均拒符号链接。作品列表采用SQLite `mode=ro`，不调用会创建/迁移业务库的连接助手。

- 作品：`{"work_key":"服务端key"}`。
- 季：`{"work_key":"服务端key","season":1}`。
- 集：`{"work_key":"服务端key","season":1,"episode":2}`。
- 全库：仅声明global的固定白名单操作可用 `{"kind":"global"}`。
- 版本在work_key中固定，不接受另传variant改变身份。

除 `skip_rule` / `skip_aniskip` / `calendar_backfill` 外本文件列举操作的parameters严格为空对象。`skip_rule` 精确字段为 `revision`、`intro_start`、`intro_end`、`outro_duration`，时间单位秒、0..3600。`calendar_backfill`参数为 `{"limit":10}`，严格整数1..20。`skip_aniskip` 精确字段为 `revision` 和 `mal_id`，且必须指定season；不会自动搜索模糊片名。

## 预检与执行

`GET /api/admin/workbench/features`、`GET /works`、`GET /works/{key}` 无业务写、外部写探针或AI。作品列表最多返回200项；映射查询有20000条预算，单次范围最多500映射/2000相关文件；文本单文件8MiB。只操作映射STRM和同stem侧车，不扫描实际视频库。无法确定身份、缺库、坏XML、软链接、未知保护结果均返回明确错误。

`POST /preview` 接收 operation_id、scope 和 parameters。在 `workbench-previews/` 目录（0700）内持有 `.previews.lock`，独占发布随机 48 位十六进制 ID 命名的冻结记录。文件为 0600，单条至多 4 MiB，15 分钟过期。至多保留 256 条符合命名格式的记录。清理仅处理最后修改已超过一小时、已过期、结构合法且文件身份未变的本服务记录。异常同名项占用名额并保留，无关文件不动。预检前后核对文件集合、内容和属性，响应只给出摘要、变更、警告及可执行状态。

`POST /run` 仅接收 preview_id、revision、idempotency_key，将服务端冻结参数交给共享automation队列。业务执行再次检查TTL、作品身份、文件快照及配置。写操作进入共享维护窗口和作品锁，核对播放会话、收藏/置顶/未完播及未决保存intent。NFO/字幕复用现有原子替换，保留owner/group/mode及ACL/xattr；新侧车无覆盖发布。取消在文件原子提交边界响应，已经完成的部分写入不会伪装回滚。

图片清理不调用会重新扩大候选的全库apply，而复用原有plan/references并只处理冻结清单；每次删除采用目录描述符和NOFOLLOW，避免目录软链替换逃逸。预检后新出现的孤儿不会被本次执行删除。扫描或引用改变立即停止，部分已删数量如实报告。

## 跳过规则revision与未知写结果

`application/library/skip_journal.py` 负责版本化规则和单作品写入意图，各限 1 MiB。执行与核实统一先取作品锁，再取规则锁。执行仍先取维护窗口。意图落盘前不会联系插件写入，缺少有效作品键、分集证据或规则版本时停止。核实时只读取插件片段，全部相符后才提交规则并移除意图。若规则已发布且同一条规则完全匹配，核实只整理意图，不递增第二次。

`GET /api/admin/workbench/skip-rules` 返回 `{revision,rules,intents}`。全局规则revision防止并发旧表单覆盖；插件写入前持久化intent，成功确认并保存规则revision后才删除intent。超时、确认失败等返回unknown，intent阻止自动或人工原请求盲目重试。

管理员可调用 `POST /api/admin/workbench/skip-rules/reconcile`，body精确为 `{work_key,revision}`。此操作只GET核对原intent全部目标片段已完整投影，再更新本地规则revision并清intent，**不发送第二次插件写**。尚未完整投影的unknown/partial继续409拒绝确认，需在插件侧核实处理；不会为了按钮恢复而清掉保护记录。

## 离线验证

在开发虚拟环境内：

```sh
.venv/bin/python -BI apps/server/tests/test_workbench.py
.venv/bin/python -BI apps/server/tests/test_workbench_media.py
.venv/bin/python -BI apps/server/tests/test_workbench_metadata.py
.venv/bin/python -BI apps/server/tests/test_workbench_calendar.py
```

当前离线回归覆盖冻结记录的权限、硬链接、过期与保留、实际合成 EBML/Cues 中文字幕、插件片段模拟写入和回读、AniSkip 冻结区间、提交结果未知后的核实、元数据引用保护和日历 CAS。测试只使用临时文件和合成数据，真实设备状态不变。见 [Round 2 验收](../archive/audits/architecture-round-2.md)。

## 独立复审发现与修复（2026-11-27）

- MKV原固定651字节Range截断较长对白：改为按完整EBML Block/BlockGroup声明读取并核验，每元素至多1MiB、总字幕块至多64MiB；不支持的lacing明确拒绝。真实长对白fixture核对完整末尾标记，不能以部分字幕伪报complete。
- 原EBML parser会按恶意Tracks字段声明大分配：Web适配给精确源文件安装bounded reader，单次read至多1MiB、累计32MiB/20万操作、禁止越界seek；真实1GiB Codec声明fixture在读取前拒绝、无字幕发布。
- 旧宿主JELLYFIN_API_BASE可能覆盖到另一实例：所有本轮skip/扫描检查/intent核实先验证旧模块base与配置JELLYFIN2_API严格一致，错配409且零请求，不把Jellyfin2凭据发送到旧实例。原宿主CLI兼容默认不受全局改写。
- Legacy裸作品名只在映射唯一落到同名的明确年份目录时接受；多个翻拍年份冲突拒绝。日历新增使用已核实canonical含年份标题，不能在未来追更时据裸名创建重复目录。
- People磁盘的额外独立适配由 `workbench_people_images.py` 提供：显式People roots、活跃姓名及完整图片引用样本、扫描/引用/文件冻结保护；仅处理有确定身份的未引用头像与人物元数据文件，未知姓名保留。此项不同于本文件的library孤儿图片清理，也不同于人物API治理。详见主功能矩阵。

- 鉴权网络边界：人员、Intro Skipper与TMDB日历调用均拒绝HTTP重定向。真实双本地HTTP fixture验证跳转目的地零请求，避免鉴权header或TMDB query key外传；异常响应显式关闭，不泄露query中的key。
