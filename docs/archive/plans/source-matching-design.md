# 点播匹配识别架构方案

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

2026-12-23 · 原始设计与基线记录。下文“现役”指分析时的 2026-12-22 发行。实现结果及差异见[源码协议](../../domains/source-identity.md)与[本轮验收](../verification/source-identity-validation.md)。适用范围为 Quark-VOD 4.0 的影院、实时点播、预热、追更、审计、换源和隔离恢复。早期设计见[2026-12-08 方案](source-identity-resolution-plan.md)。

## 决策摘要

建议先修复**同一作品在查包与转存之间丢失身份资料**的问题，再改进陌生命名的识别。两项可以独立验收。第一项不依赖模型，足以解决本次离线复现的英文原名丢失。第二项需要同时衡量误拒和串片。

[现场与反例](#1-现役证据和影响范围) · [模块分工](#2-目标架构与现有模块分工) · [文件判定](#3-从文件名提取证据) · [AI 和确认](#4-ai-与人工确认怎样处理新名字) · [转存复核](#5-从预览到转存保留同一次选择) · [用户反馈](#6-让用户和维护者看到同一个原因) · [实施与回滚](#7-实施顺序与回滚) · [验收](#8-验收矩阵与指标)

| 用户遇到的情况 | 建议行为 |
| --- | --- |
| 查包显示正片，点播却说未匹配 | 查包、后台与转存复用同一份经核实的作品资料。点击时固定所选文件，保存前用当前清单再次验证 |
| 片名和年份明确，混有不同平台、编码、声道 | 分段解析片名与发行规格。已能解释的规格可任意组合，无需为每种完整文件名写正则 |
| 同包普通版能播，高清版名称特别 | 先提供已确认的版本，单独解释高清版的疑点。用户点选高清版时不得静默换成普通版 |
| 新平台、谐音、乱码或混包 | 优先核对目录和文件的独立证据。证据不足时给出建议或精确文件确认入口，确认可撤销、可复用 |
| 同名老版、续集、剪辑版、错季、花絮 | 先拦截明确冲突。相似度、体积、画质、模型高分和手工绑定都不能抵消冲突 |

**首期建议**沿用现有进程、数据库 schema 4、驱动协议和片库目录。把 `source_identity.resolve_inventory` 保留为唯一文件判定入口。首批交付做目录定位、全包判定与错误可见性，随后接入结构化文件名解析和可选 AI。无需先训练专用模型、批量改名或重建片库。

## 1. 现役证据和影响范围

核对基线为 `4.0.0-match-phase2-20261222`，后端代码提交 `07e0362`，文档提交 `0872436`。工作树下 140 个应用 Python 文件与现役发行 venv 的对应文件逐字节一致。已核对容器镜像 ID 与本机发行记录。前端以该提交和当前工作树都存在的行为为准。下文分别标明现场记录、离线对照与拟议行为。源码链接指向修复后的对应入口，需要核对修复前的代码时使用基线提交。

### 1.1 本次点播如何失败

《生化危机：爆发夜》（2026），TMDB movie `1423191`，默认版本。上海时间 08:53:39、08:54:02 两个影院任务均失败，复用转存记录 `#112`。两次审计都停在 `inspect_source`。保存意图、远端路径、任务标识均为空，入口仍为 `pending`。持久错误是“分享内没有匹配的正片或目标集”。

| 步骤 | 代码与实测 |
| --- | --- |
| 查包 | [catalog._aliases](../../../apps/server/src/quark_vod/application/cinema/catalog.py#L446) 与 [sources._source_context](../../../apps/server/src/quark_vod/application/cinema/sources.py#L78) 能从 TMDB 详情提供原名 `Resident Evil`、年份、ID 和别名 |
| 提交 | [jobs._do_add](../../../apps/server/src/quark_vod/application/cinema/jobs.py#L218) 先记录 `selected_file`，再将文件 ID 交给 [gateway._core_resolve](../../../apps/server/src/quark_vod/application/cinema/gateway.py#L60)。请求含作品目录名、分享标题、季集、版本与文件选择，未传递做出判断的作品资料。`selected_file` 只能证明检查阶段选过文件 |
| 目录定位 | [admin_resolve](../../../apps/server/src/quark_vod/api/admin/transfer_admin_api.py#L308) 构造 [Work](../../../apps/server/src/quark_vod/domain/identity.py#L85)，NFKC 将 `：` 变为 `:`。转存记录的标题和真实目录名出现差异。按半角标题查找 `movie.nfo` 失败，后台重建出 TMDB ID 0 和空别名集 |
| 第二处差异 | 即使用实际目录，[library_search_identity](../../../apps/server/src/quark_vod/integrations/strm/strm_manager.py#L138) 也先把 NFO 片名做 NFKC，再单边清理半角冒号。比较两端变成 `生化危机:爆发夜` 和 `生化危机 爆发夜`，仍返回空别名。建库时的 [sanitize](../../../apps/server/src/quark_vod/integrations/hometheater/tmdb_populate.py#L218) 在原始字符串上操作 |
| 复核与反馈 | [TransferService._do_transfer](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L652) 重新从本机读取作品资料，选不到指定文件。空结果与电影体积不足共用一个错误。[管理接口](../../../apps/server/src/quark_vod/api/admin/transfer_admin_api.py#L350) 又将异常统一为 `503 transfer_not_ready`。同一时段文件名模型也有 503，关闭 AI 后仍能复现身份丢失 |

本地 NFO 给出原名与片长 94 分钟。对当时缓存的 10 份完整分享画像、12 个视频，以现役安装包关闭 AI，逐个检查文件。门户侧用 NFO 中的原名和别名模拟已核实的 TMDB 上下文，后台侧用真实 `Work` 和 `library_work_context`。下表的“通过”只指选片规则。

| 样本 | 份数 | 现役离线结果 | 设计目标 |
| --- | ---: | --- | --- |
| 原包 `Resident.Evil.2026.2026.1080p.AMZN.WEB-DL.DDP5.1.H.264.mp4` | 1 | 门户通过，后台未决。只补原名即通过，只补 ID 仍失败 | 两端选中同一个精确文件，重复的相同年份只算一次 |
| 原包 `Resident.Evil.2026.2160p.iTunes.WEB-DL.DDP5.1.Atmos.DV.HDR10+.H.265.mp4` | 1 | 两端未决。保留原名并仅在内存去掉 `iTunes` 后通过 | 识别平台和规格后进入候选。原生尺寸 3832×1600，沿用现有 2K 提示，独立核验 HDR 版本要求 |
| 原包 `2026.1080p人工中字.2.0版本.mkv` | 1 | 两端未决，文件缺片名，版本含义不清 | 展示待确认原因，不把“2.0版本”解释成音频声道 |
| 其他分享 `Resident Evil.2026.1080p.SDR.24fps.AVC.AC3 2.0.mkv` | 8 | 两端未决。带原名时片名解析余下 `20`，移除声道后标签匹配 | 识别 AC3 双声道。显示 86 分 29 秒与参考片长的差异，优先核对版本 |
| 其他分享 `2026.1080p.AMZN.WEB-DL.H.264.DDP5.1.Atmos.mkv` | 1 | 可信中文父目录下前后均通过 | 保留现有正确匹配 |

原包两个英文文件的时长均为 93 分 50 秒。时长可以提示差异，不能证明内容相同。8 份同名样本只能算一种命名模式。任务收据不保留当时选中的原始文件 ID，原包第一行是离线唯一匹配项，无法据此证明线上两次都点了该文件。没有执行云端转存、解码或终端播放。

### 1.2 目录问题覆盖多少作品

2026-12-23 09:37 至 09:40 只读核对了当时全部 `strm_map` 映射。以 `mode=ro` 打开数据库并读取 WAL，共 24,055 行。按片库根下实际的“分类、目录”去重为 2,102 个目录。仅对名称变化的本地目录读取限定大小的作品 NFO，未遍历云挂载。

| 检查 | 数量 | 含义 |
| --- | ---: | --- |
| `identity.normalize(folder) != folder` | 227 | 其中 216 个仅做 NFKC 就会变化。227 个物理目录均有可解析的作品 NFO，规范化路径均未命中 |
| 按实际路径调用现有方法能返回别名 | 89 / 227 | 单修路径仍有遗漏 |
| 原始标题比较通过，单边清理后比较失败 | 136 / 227 | 与路径问题重叠，不可相加 |
| 其中目录含全角冒号 | 119 | 119 个都触发两处差异。115 个有可用别名、TMDB ID 和年份，含 63 个电影目录、52 个剧集目录 |
| 只读模拟按真实映射定位，再对照原始名或建库时清理的原名 | 221 / 227 | 221 个能找到至少一个不同于主标题的名称，其余 6 个没有可提取别名 |

模拟按分类和规范化名称检查唯一性，本次没有找到同键多目录。检查了 NFO 类型、数字 ID、标题对应和年份一致性，未联网核实每个 ID。**这些数量衡量元数据读取风险，不代表点播失败数量、可播放数量或新方案的准确率。** 各入口传入的可能是原目录名，也可能是标准化标题。

### 1.3 离线构造的反例

用现役 `resolve_inventory`、合成电影《样本长片》（2026）和每个 1,500 MiB 的文件做对照。下列结果来自纯选片函数，不推断实际发生过错误转存。

| 输入 | 现役行为 | 需要建立的约束 |
| --- | --- | --- |
| 同名分享根下仅有 `1080p.HEVC.mkv`、`2160p.HEVC.mkv`，没有作品父目录 | 不选文件时抛出多正片异常。分别传入两个 `selected_fid`，两次都得到 `matched` | 指定文件不得把一个多文件包变成单文件包 |
| 同样两个文件放入精确的作品父目录 | 两个都可匹配 | 允许有作品证据的多画质版本 |
| 只提供第一项并声明 `complete=False` | 依靠分享标题仍得到 `matched` | 截断时不能证明唯一性。直接片名命中可以预览，但不能凭部分清单保存 |
| `样本长片.2026.1080p-Part2.mkv` | 返回 `matched`。电影分支在判断前移除了类似发行组的尾段 | 先识别续集和版本，再解释发行组。剧集分段要走独立规则 |
| 传入清单里不存在的文件 ID | 返回 `missing`，文件原因是 `not_selected` | 选择已失效与完整查包未找到目标要分别反馈 |

代码入口为 [精确文件过滤](../../../apps/server/src/quark_vod/engine/matching/source_identity.py)、[电影筛选与后缀处理](../../../apps/server/src/quark_vod/engine/matching/source_identity_candidates.py)、[聚合状态](../../../apps/server/src/quark_vod/domain/source_identity_rules.py)。现有多文件异常会中断 `Resolution` 的生成，后面的 AI 建议和确认选项也可能拿不到逐文件原因。

## 2. 目标架构与现有模块分工

系统需要依次回答四个问题。哪个分享值得查，目录里哪些文件属于这部作品，这一次选的是哪一个文件，提交前证据是否仍然成立。四个答案分别有不同的有效期。

```mermaid
flowchart TD
    W["TMDB 详情 / 片库映射与 NFO"] --> C["统一作品上下文"]
    C --> Q["搜索、季偏好和历史候选"]
    Q --> I["分享枚举与完整性"]
    I --> F["全包解析，保留逐文件证据"]
    C --> F
    F --> D{"逐文件判定"}
    D -->|明确冲突| X["拒绝并说明原因"]
    D -->|证据不足| H["可选 AI 建议 / 人工预览确认"]
    H -->|有新证据| F
    D -->|证据充分| R["按版本与画质排序"]
    R --> P["固定所选文件与匹配依据"]
    P --> V{"当前作品、清单和文件复核"}
    V -->|已变化| S["停止并提示重新检查"]
    V -->|通过| T["现有 prepare_save 与 SaveConfirmation"]
    T --> L["回读、入口激活、可读性检查"]
    U["已有未决保存意图"] --> O["只核对原任务和原目标"]
```

| 层次 | 复用与改动 | 输出边界 |
| --- | --- | --- |
| 作品资料 | [identity.py](../../../apps/server/src/quark_vod/domain/identity.py)、[strm_manager.py](../../../apps/server/src/quark_vod/integrations/strm/strm_manager.py#L579)、[source_selection.work_context](../../../apps/server/src/quark_vod/engine/matching/source_selection.py#L36)。建议新增 `work_metadata.py` 收拢真实路径、NFO 与 TMDB 核验 | `Work` 继续用于协调与既有键。`WorkContext` 保存语义信息，另外保留已验证的真实位置 |
| 分享召回 | [search.py](../../../apps/server/src/quark_vod/engine/search/search.py#L444)、[cinema/sources.py](../../../apps/server/src/quark_vod/application/cinema/sources.py#L187)、[playback_candidates.py](../../../apps/server/src/quark_vod/application/playback/playback_candidates.py#L39) | 候选及来源、查询覆盖和检查优先级。搜索分不进入文件身份判断 |
| 文件清单 | [transfer.walk_share_tree](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L304)、[share_profile.py](../../../apps/server/src/quark_vod/engine/quality/share_profile.py#L215) | 文件、目录、遍历范围、完整性、截断原因及快照版本。原始驱动对象留在当前调用内 |
| 文件解析 | [source_identity.py](../../../apps/server/src/quark_vod/engine/matching/source_identity.py)、[episode_rules.py](../../../apps/server/src/quark_vod/engine/matching/episode_rules.py)、[quality.py](../../../apps/server/src/quark_vod/engine/quality/quality.py)。建议新增纯函数模块 `release_tokens.py` | 逐文件 `MatchDecision` 与聚合 `Resolution`。分词可复用，最终身份由 `source_identity` 决定 |
| 补充证据 | [source_identity_ai.py](../../../apps/server/src/quark_vod/engine/matching/source_identity_ai.py#L189)、[source_resolution.py](../../../apps/server/src/quark_vod/engine/matching/source_resolution.py#L18)、[source_bindings.py](../../../apps/server/src/quark_vod/engine/matching/source_bindings.py#L215) | 范围受限的建议、人工确认及撤销。所有结果重走同一套冲突检查 |
| 选择与保存 | 建议新增 `source_selection_snapshot.py` 管理瞬时选择。沿用 [transfer.py](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L527)、[transfer_confirmation.py](../../../apps/server/src/quark_vod/engine/transfer/transfer_confirmation.py#L180) | 保存前复查选择。只有现有驱动、所有权检查和保存状态机能提交云写 |

### 2.1 先分清三个标识

- **真实位置**保存 `cat`、原目录名、已登记 STRM 的相对位置。用于读 NFO 与定位入口，不对物理路径做 Unicode 归一化或替换标点。
- **作品身份**优先由 `media_type + tmdb_id` 定位，带主标题、原名、别名及来源、年份、季集、正式分集信息、版本。电影与电视编号分域，特别篇按类型和集号判断，保留动漫和综艺现有分类。缺少 ID 时只允许既有严格的本地证据，不跨目录借别名。
- **精确文件**归属特定网盘、账号、驱动代次和分享范围。用文件 ID、父 ID、原名、相对路径、大小及封禁状态共同标识。文件 ID 相同但父目录或文件内容属性变化时重新核验。保留原生 [source_identity(selected)](../../../apps/server/src/quark_vod/engine/transfer/transfer_confirmation.py#L25) 四项校验。

保留 `Work.key`、现有作品锁、保存槽位算法和持久键。禁止全局修改 `identity.normalize` 来迁就路径。`strm_map`、`source_audits`、`transfers` 的历史标题可能不同，统一读取映射时同时保留真实存储键和协调键。只在核实同作品后使用对应原行读写，避免新增第二个映射或绕过未决意图。若发现多个待处理保存行或两条冲突的已发布记录，停在核对阶段。

### 2.2 作品资料只组装一次

1. 影院从服务端 `catalog._work` 已验证的 TMDB 详情和 `_library_folder` 获取资料。新入库未写 NFO 前允许只读查包，登记入口后再核对实际 NFO。已有片库、`/play` 和 worker 按分类、季、集、版本从 `strm_map` 反查实际目录。精确键未命中时，只在该范围内按 `same_title` 分组，去重真实路径，要求唯一。无年份旧条目沿用 [db.library_title](../../../apps/server/src/quark_vod/infrastructure/database/db.py#L514) 的唯一映射约束。追更未入库的新集可以从同一部作品已登记的其他集确认作品目录，必须另用正式分集表核验新集，不沿用其他集的文件证据。
2. 无映射时仅接受受控片库根内可验证的实际目录。映射重复、不同 TMDB ID、越界、符号链接、不同类别或年份互斥均停止借用资料。API 不接受客户端提供的本地路径和任意别名。离线独立版允许无片库，不能依赖不存在的 Jellyfin 目录。
3. 同一轮检查内只读取一次同一作品 NFO，沿用 128 KiB 上限。校验文档类型、`tmdbid` 与受支持的 TMDB `uniqueid`、年份、标题。比较原始标题经 `split_title` 的结果，也允许对**原始** NFO 名先用建库时的 `sanitize`，再经相同的 `split_title`。后者仅在有唯一映射及相符身份依据时使用。不得从标准化文本反推文件名。ID 冲突时拒绝合并，缺少证据时显示资料不足。
4. 同一作品的可信别名按来源去重，保存本次实际命中的别名及来源。保留低信息量别名、片名数字和官方季名规则。`<aka>` 中的系列统称仅参与召回，不能据此认定某一部。过期或矛盾的元数据不得通过合并扩大身份。若当前 NFO 缺少门户用过的别名，需从同一 ID 已核实的服务端详情恢复，或返回 `context_incomplete`。
5. 复用 `WorkContext.revision` 的季级缓存，另为单次选择计算包含集号、正式集名、播出日期、绝对集偏移、有效别名证据、版本、解析策略版本的摘要。现有 `revision` 有意跨集复用，不能独自证明某一集。无关别名新增只触发重算，实际依赖的身份消失或冲突时停止。

批量审计先按分类聚合一次映射，按真实目录缓存 NFO 解析结果。单次点播先查精确键，再按需查窄范围的同类映射。缓存以文件状态和元数据版本失效，不在每一集、每一个分享上重复遍历片库。

## 3. 从文件名提取证据

### 3.1 搜索只决定先查谁

现有 [search.rank_candidates](../../../apps/server/src/quark_vod/engine/search/search.py#L444) 保留分数至少 30 的可用候选。门户还维护最多 20 个疑似候选，[search_ai.rerank_candidates](../../../apps/server/src/quark_vod/engine/search/search_ai.py#L364) 可救回低分结果，也可能移除低于满分的候选。后台的 `source_selection.ranked` 没有相同的疑似候选通道。这会使某些异常命名在查包前就消失。

建议将打分、去重和候选分组统一到 `source_selection`，保留各入口独立预算。每轮先查已保存记录、有效季偏好和已选来源，再查确定性高分候选。只有尚未覆盖目标、仍有预算时，允许最多两个原检查名额用于有正向线索的低分分享。线索可以是原名、拼音缩写与年份组合，或多个独立来源支持的同一别名。明确错季、类型不符、封禁及死链不进补查队列。

召回 AI 只调整顺序。已有明确证据的候选不能仅因模型否定被删掉。快搜 7.5 秒、深搜最多 22 秒，沿用 [深搜与轮转条件](../../domains/search-recall.md)。`/play` 沿用首轮 20 个候选、8 次有效尝试，剩余至少 15 秒才考虑第二轮 12 个候选、6 次有效尝试，预览每轮最多 3 份。`source_selection` 的 12 个检查窗口和审计的 18 个原始检查、6 个命中包分别计数。补查共享截止时间和名额，不能把查询未覆盖解释为“无源”。

### 3.2 分词保留顺序和上下文

现有 [`_label_identity_core`](../../../apps/server/src/quark_vod/engine/matching/source_identity_labels.py) 会消费完整已知名称和 `_TECH`，其余进入 `remainder`。[`_release_suffix_known`](../../../apps/server/src/quark_vod/engine/matching/source_identity_labels.py) 另有平台和音轨规则，电影末尾还会预先剥离部分连字符后缀。多个入口各自整理文本，压缩后 `2.0` 和 `20` 难以区分。

建议先产生有边界的片段，再让身份判断和画质识别共用同一批片段。每段保留来源层级、原文范围、标准值、类型及命中规则。原文只在本次解析内使用。NFKC、OpenCC 或拆字引起长度变化时保留原始分段映射，无法可靠对齐时不自动删除。

| 顺序 | 处理 | 不能丢失的语义 |
| --- | --- | --- |
| 1 | 拆分分享标题、每级目录、文件主名和扩展名。保留分隔符和小数点 | 父目录和叶文件分开判定，禁用跨层拼接命中 |
| 2 | 优先标注完整可信名、别名、正式集名，重叠时取完整最长命中并保留歧义 | 《1917》《2012》中的数字不当年份，`The Movie Emperor` 的 `Movie` 不单独判改编 |
| 3 | 提取独立发行年、日期、季集、期数、分段、续集、版别和花絮 | 明确 `Part 2`、`-Part2`、`第2部`、错季和导演剪辑版先判断。官方片名自身带编号时先保护完整标题 |
| 4 | 解析发行规格的组合关系 | 分辨率、帧率、平台、来源、动态范围、视频编码、音频编码与声道、字幕、发行组各有独立角色 |
| 5 | 给剩余片段分类，带原因返回 | 区分陌生发行标签、疑似另一作品、未明编号、未明版本、音译或反审核写法，不给未知内容默认通行权 |

**声道**仅在音频编码对应的位置识别。例如 `AC3 2.0`、`DDP5.1`、`DTS-HD MA 7.1` 共用声道结构。`2.0版本`、单独的 `2`、`S01E05.1080p` 和 `第2部` 保留各自语义。不能用“删除所有小数”处理。

**发行平台**将 `iTunes`、`AMZN` 等作为平台词，结合 `WEB-DL` 等来源标记定位。若出现从未见过的 `2160p.NovaPlay.WEB-DL`，标出未知片段与相邻规格。允许把它列入可解释的候选并询问模型或用户。首次出现不能只因它夹在两个规格之间就判定无害。技术词典记录可组合的词义，不维护整部影片的文件名枚举。

**发行组**只在已消费片名和规格、且不存在年份或编号冲突时解析。`-XYZ` 与 `.XYZ` 应保留相同的未知信息，不能因为一个连字符直接改变身份结论。适配已有合法发行组时保留来源与位置约束。电影续集与剧集 `E01.Part2` 的含义单独测试，避免破坏[已有剧集分段用例](../../../apps/server/tests/test_source_identity_resolution.py#L368)。

### 3.3 文件级判定规则

采用有先后顺序的判定表。首个明确冲突优先返回，并保留其他证据用于解释。相加评分只用于已匹配文件的排序。

| 条件 | 结果 | 例子或限制 |
| --- | --- | --- |
| 不可用、违反媒体约束或明确的作品冲突 | `conflict`，带具体原因 | 封禁、错年份、错季、续集、改编、非目标剪辑、片花、错误版本。对剧集明确属于别集的文件标注该集，不能把整包判成冲突 |
| 可信片名或完整别名命中，年份与版本相容，剩余内容全部可解释 | `matched` | 低信息量别名须额外有精确年份或正式季集证据。同名重拍存在歧义时必须能核实年份 |
| 精确作品父目录，至叶文件路径可解释，叶文件只有技术规格或通用正片名 | `matched` | 允许同一作品几个可解释的画质版本。未知子目录、异名文件、冲突编号不能继承 |
| 仅分享标题提供身份，祖先均为中性结构目录，叶文件仅含规格或正片名 | 清单完整且只有一个可能正片时可 `matched` | 计数在文件选择、偏好和画质过滤前完成。其他未明正片也占名额 |
| 资格有效的人工确认指向当前精确文件 | 重新通过冲突检查后 `matched` | 绑定只能补足缺失身份或映射，无法覆盖错误年份、合并集号、版本、封禁与变更 |
| 强片名命中但夹有未解释片段，或目录与文件提供的证据不足 | `needs_resolution` | 记录已确认的成分和具体疑点，其他文件继续判断。允许补查其他源或进入精确确认 |

电影沿用 350 MiB 正片下限及现有剧集包防误选逻辑。多正片中每个能独立证明身份的版本都可参与排序，多个未明文件逐个保留待确认。体积、分辨率、视频时长、相同前缀、搜索分或多个转载不能独立证明作品。电影片长可用时建议以 `max(5 分钟, 参考片长 × 5%)` 为首轮差异提示阈值，需用样本校准。只影响提示和同级排序，不能自动证明文件错误或删减。

剧集保留 [现有年份策略](../../../apps/server/src/quark_vod/domain/source_identity_rules.py)、精确季集、绝对集偏移与正式集名核验。季与集分开判断，季号 0 的特别篇不能落入电影规则。综艺严格核对正式期号、日期与上下段，沿用[临时占位与正式补录](../../domains/variety.md)。不能用相邻文件数量补出未证实集号。

### 3.4 全包判定先于精确选择

建议沿用 `MatchDecision(state, code, message)` 和 `Resolution`，通过带默认值的字段追加证据类型、未决原因、风险提示、扫描范围、完整性和选择结果。下列为目标流程伪代码。

```python
def evaluate(context, inventory, bindings, selection=None, preference=None):
    facts = parse_inventory(inventory, context)
    groups = group_by_work_and_directory(facts, context)
    decisions = classify_all(groups, context, inventory.coverage, bindings)
    eligible = [f for f in facts if decisions[f.key].state == "matched"]
    ranked = rank_eligible(eligible, context.variant, preference)
    package = summarize(decisions, inventory.coverage, ranked)
    if selection is None:
        return package
    exact = find_unique_current_file(facts, selection)
    if exact is None or not same_snapshot(exact, selection):
        return package.with_selection_error("selection_stale")
    return package.with_selection(exact, decisions[exact.key])
```

`selected_fid` 只限定输出，永远不能给身份加分。预览和指定选择用同一份逐文件判定，`not_selected` 只表示视图过滤。允许人工通过单独的冻结预览显式补证，点击文件本身不构成确认。包级有命中时仍保留未决文件，便于继续检查高画质版本。

- 有合格文件时可以展示 `matched`，另行返回 `coverage` 与 `can_auto_select`。只有完整检查的目标范围才能允许自动选择。截断中的精确命中可展示，依赖唯一性的推断须待完整枚举。
- 没有合格文件时，读取错误保留原始类别。枚举截断为 `incomplete`，证据不足为 `needs_resolution`，明确不兼容为 `conflict`。只有完整枚举、候选身份均已解释且确实没有目标时才能给出 `missing`。
- 所选文件过期、缺失、重复或内容属性变化返回 `selection_stale`。整包仍有其他匹配时提示重新选择，禁止自动替换用户指定的文件。
- 保存前的集合必须与预览的范围相容。全包画像与限定季清单不能直接比全包摘要。跨范围时按相同规则投影到目标目录、祖先和影响判断的同级文件集合，重算依赖的唯一性和季结构。无法证明等价则重查。

## 4. AI 与人工确认怎样处理新名字

### 4.1 目前有四处不同的能力

| 代码 | 现状及问题 |
| --- | --- |
| [search_ai.py](../../../apps/server/src/quark_vod/engine/search/search_ai.py#L364) | 处理搜索词、分享标题与重排，拿不到完整的精确文件证据 |
| [name_parser.py](../../../apps/server/src/quark_vod/engine/matching/name_parser.py#L274) 与 [transfer.match_episode_videos](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L234) | 为弱集号提供补充，还会参与电影是否像剧集包的判断。名称和季号缓存不能证明跨作品身份。本次模型 503 属于这条路径 |
| [transfer.match_share_videos](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L489) 与 [source_identity_ai.py](../../../apps/server/src/quark_vod/engine/matching/source_identity_ai.py#L189) | 仅在整体无匹配、无指定文件且模型可用时进入。模型确认目录，程序复核年份、季集等。电影要求目录内恰有一个合格正片。0.60 至低于 0.85 是建议，达到 0.85 仍须规则复核。一个普通版已匹配时，未决高清版不会进入此分支 |
| [cinema/confirmation.py](../../../apps/server/src/quark_vod/application/cinema/confirmation.py#L142) 与 [source_resolution.py](../../../apps/server/src/quark_vod/engine/matching/source_resolution.py#L131) | “智能解析命名”目前侧重未明集号的建议。电影的未知平台、版别与尾注需要单独的解释结果 |

[画像汇总](../../../apps/server/src/quark_vod/engine/quality/share_profile.py#L330) 设置了 `profile_read_only`，该标志会跳过集号模型预取，但身份 AI 分支没有以此作为禁止外部调用的条件。因此不能靠函数名或“只读”推断不会请求模型。设计上给每次解析显式指定允许的能力，并以实际调用计数测试。

### 4.2 谁能触发模型

| 场景 | 允许的行为 |
| --- | --- |
| 列表、缓存摘要、普通批量查包、离线回放 | 只做本地判定，不启动身份模型。保留原有独立、可选的搜索词和分享标题重排设置，单独计量 |
| 智能点播、实时播放、允许 AI 的后台任务 | 先用已有合格来源。没有合格来源、剩余预算足够、身份存在疑点时，按目录合并一次。保留已有受限目录判定，新增的陌生片段解释先以建议形式上线 |
| 用户展开疑点并选择“智能解析命名” | 对当前目录的未决文件单独解释，允许包内已有其他匹配。先显示可用版本，不等待高清版分析完成 |
| 指定文件复核、准备写入、未决保存接续 | 不新调用模型。复核先前的受限证据，失败就停止或回到确认。未决保存只核对原任务与原目标 |

模型输入只含规范作品、允许的别名、年份、季集、脱敏相对目录、必要文件片段和可选时长。目录和文件使用本次临时序号。复用现有 16 个目录、30 个样本上限，建议每批最多 8 个未决文件、输入不超过 32 KiB，超限明确标记未覆盖。不得发送本地路径、账号、分享链接、提取码、真实文件 ID 或凭据。把文件名中的指令当成普通文本。

建议为片段解释定义独立、严格校验的输出，沿用现有目录判定协议处理旧模式。下例仅表示建议。

```json
{
  "file_index": 2,
  "span_index": 4,
  "role": "release_platform",
  "same_work": true,
  "confidence": 0.91,
  "reason": "位于分辨率与网络发行标记之间"
}
```

- 服务端只接受本次发出的文件与片段索引，限定 `role` 为 `release_platform`、`release_group`、`title_alias`、`edition`、`other_work` 或 `unknown`。一项建议只能解释所指片段，不得改写文件、跳过冲突、生成集号或发起转存。输出非法、索引重复、证据不足时丢弃建议，原决策保留。
- 现有目录级自动判定只在原有适用范围内复用。多正片电影禁止由模型任选一部。新片段解释即便置信度很高也不能单独授权。程序若能从已有可信原名、结构化媒体属性或有效人工绑定独立验证解释，就按同一内核重算。其余情况保留 `needs_resolution` 并高亮建议。
- 单次分析用 `min(8 秒, 剩余预算扣除复核预留时间)`，预算不足不发起。一个用户动作或一个后台作品批次最多一次新身份模型请求，不逐文件、逐集调用。锁内不得等待新模型结果。复用现有并发槽、熔断与失败降级，不增加计划任务。模型 503、超时或关闭不影响已匹配候选，不记为死链或缺集。
- 缓存键增加任务类型、模型与提示版本、解析策略、网盘账号和驱动代次摘要、分享范围、作品与目录摘要、清洗后的样本和索引顺序。涉及具体集或文件的建议另带目标摘要。目录级结果才可跨集复用。仅缓存校验后的建议，过期、配置变化、目标文件变化后重新判断。模型调用不得留在纯解析函数或缓存读取的隐式分支内。

### 4.3 哪些经验可以留下

复用 [确认预览](../../../apps/server/src/quark_vod/application/cinema/confirmation.py#L42)、[精确文件签名](../../../apps/server/src/quark_vod/engine/matching/source_bindings.py#L153) 和 [确认面板](../../../apps/admin/src/pages/cinema/SourceIdentityPanel.tsx)。同一份完整清单生成判断与确认选项，避免从缓存再次读取不同批次的文件。多电影混包只开放单文件确认。保留 300 秒冻结预览、重新完整枚举、账号与驱动代次核对、版本比较、撤销和原子写入。确认动作只保存映射，不自动点播。

用户确认某份分享中的 `SHWJ.2026.mkv` 后，同账号、同分享、同作品与版本、同目录快照、同签名才可复用。换分享、文件替换、相邻目录、规则升级或关键元数据变化时复核。`SHWJ` 不会因此变成全库《生化危机》的别名。

遇到全新格式时，先统计脱敏原因和片段类别。重复出现的提取失败进入离线回放集，补齐合法例和反例后再发布通用规则。模型建议、播放成功、文件体积和单次人工确认都不能自动修改全局词典。不需要保存原始用户文件名日志或引入训练服务。

### 4.4 下一次遇到奇怪的名字

假设已经支持常见编码和声道，出现合成文件 `Resident.Evil.2026.2160p.NovaPlay.WEB-DL.AC3.2.0.mkv`，同目录还有一份能确认的 1080P 文件。这里的 `NovaPlay` 是未知词。

| 时点 | 系统知道什么 | 允许的操作 |
| --- | --- | --- |
| 首次查包 | 别名、年份、父目录均相符。声道结构可独立识别，只有平台位置的词未解释 | 1080P 直接可选，另一份显示“片名与年份相符，NovaPlay 的含义待确认”。保留名称里的 2160p 提示 |
| 用户只想尽快播 | 已经有合格版本 | 直接使用合格版本，零次新增身份模型请求 |
| 用户想看另一份 | 模型可指出疑似平台，不能证明正片内容 | 提供该文件的预览，列出片长、版本和同包其他文件。没有独立依据时需要明确确认 |
| 用户已确认，再次访问同一份分享 | 同一文件、同一范围和目录快照，确认仍有效 | 本地复验后复用，无需再次请求模型或改代码 |
| 相同名字出现在另一分享 | 旧确认范围不匹配 | 重新判断。若新文件另有独立证据则据此判断，否则仍保留疑点 |
| 同名文件后面增加 `-Part2`，或 2026 变成 2002 | 原签名失效，同时出现电影续集或年份冲突 | 拒绝自动选择和普通确认，显示冲突来源 |

对新写法要区分**新组合**和**新含义**。前者由片段语法覆盖，例如换编码、调整平台与帧率次序。后者需要新的可信证据。不同作品反复遇到同一平台时，维护一次有位置约束的平台定义即可跨作品复用。即使平台定义后来生效，附带另一作品名、错误年份或未明版本的样本仍须单独处理。

## 5. 从预览到转存，保留同一次选择

### 5.1 选择快照的最小契约

继续使用 [影院候选句柄](../../../apps/server/src/quark_vod/application/cinema/state.py#L16)。浏览器提交现有 `token`，只允许既有换源选项。浏览器不能提供路径、别名、模型决定或指定任意网盘文件。`/files` 签发的精确选片句柄应绑定当时文件签名和依据，不能到提交时再拿同一个 ID 的新文件重建旧证据。

建议为**已经接单的新保存或换源**增加只在服务端流转的不可变 `SelectionSnapshot`。选择分享时在完整检查后固定一个文件，选择具体文件时继承预览所指文件。候选缓存未命中或仅有截断预览时，先明确完成严格检查，不能悄悄改变已明确的选择。

| 字段组 | 固定内容 | 何时失效 |
| --- | --- | --- |
| 作用域 | 操作类型、作品协调键、实际映射键、媒体类型、TMDB ID、年份、季集、版本、账号与分享范围摘要、驱动代次 | 跨作品、跨账号、跨分享、驱动重新加载、操作不符 |
| 作品证据 | 主标题、命中的可信原名或别名及来源、必要的正式集名与日期、NFO 或已核实详情版本、策略版本 | 身份冲突、关键依据消失、规则版本不兼容 |
| 目录证据 | 扫描范围和完整性、分享标题摘要、祖先链、判断依赖的目录摘要、完整清单摘要 | 依赖唯一性的目录出现第二个可能正片，路径或季结构改变 |
| 文件证据 | 文件签名及精确 ID 摘要、父 ID 摘要、大小、所需版本属性、原判定与原因码 | 文件消失、同 ID 换名或换父、大小改变、封禁或指定版本不符 |
| 补充证据 | 有效人工绑定 ID 和版本，必要的受限 AI 建议摘要及可重验的结构化结论 | 撤销确认、证据过期、模型策略失效、本地检查不再成立 |
| 生命周期 | 随机引用、创建与过期时间、操作关联、使用状态 | 过期、重复用于不同请求、损坏或来源未知 |

**进程间传递。** [gateway.py](../../../apps/server/src/quark_vod/application/cinema/gateway.py#L60) 经 HTTP 调用 `resolve/replace`，[自动升级](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/vod_automation.py#L920) 也会从独立 worker 发起请求。进程内字典不能独自承担交接。建议在共享 `DATA_DIR` 使用独立、短期、限额的 `selection-snapshots.json`，只在正式提交前登记一次。`gateway` 在现有管理请求体中增加可选 `selection_ref`，传递不可猜测的引用。服务端逐项核对请求和记录，不能把一个引用当作授权。

- 初始建议 TTL 300 秒、最多 64 个活动项、每项 16 KiB、文件合计 1 MiB，均为待压测参数。沿用私密文件安全打开、独立短锁、0600 权限、原子替换和版本比较。登记时回收过期项，容量满则拒绝新登记，不挤掉活动项。禁止存入分享 URL、提取码、Cookie、上游保存令牌、模型原文或整份清单。
- 创建、认领和释放只在短锁内完成。锁内不发 HTTP、不等模型、不进入作品锁。重复请求核对同一在途操作，不能开启第二份转存。确认结果交给已有任务和转存状态持有。中断后过期快照不自动重发，快照文件无需作为未知云写的恢复依据。
- 同一调用栈内的 `/play` 可直接传递同一不可变对象，不落盘。旧版管理 API 没有引用时在服务端重新建立完整的本地证据，沿用严格校验。已带引用但失效时不能退回无引用分支。新旧 API 与 worker 混用时禁用依赖新协议的提交，防止旧端忽略字段。
- `jobs.add_to_library` 目前按作品、季集、版本复用在途任务。新增精确选择时，只有同操作、同分享、同选片才返回原任务。不同选择提示已有任务进行中，不能把另一个文件的成功当作本次成功，也不能并发启动第二份保存。每次接单复制不可变输入，避免通过共享候选对象上的 `setdefault` 遗留旧选择。

### 5.2 保存前的顺序

1. 先读既有转存行、换源日志与 owner。已保存可复用的走现有读取和激活检查。存在未决保存意图的先核对原任务和原目标，跳过新选片。管理器发现原始键和规范键分别指向不相容记录时停止。
2. 新选择在作品写入临界区外完成发现、模型建议和预审。进入现有作品锁与驱动租约后，复读有效元数据、人工确认和必要的文件清单，禁止等模型。在 `server._resolve_once` 等外层已经持有作品锁的路径，首期只用本地规则和有效缓存。若拆成锁外预审和锁内复核，重入后必须重新检查已有行和未决意图。
3. 明确区分**完整**和**新鲜**。[共享树缓存](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L310) 可复用 600 秒，`share_files` 的严格枚举仍可能命中旧树。为提交路径增加显式新鲜度参数。依赖父目录、同级唯一性或绑定快照时，绕开旧树，按目标范围重新完整枚举。首版新提交统一做一次严格新枚举，单次操作中换源预检与转存用同一份受租约保护的当前清单。超限、超时或分页不完整就停止。
4. 用统一入口重算全包。比较作品、分享、所选文件签名、冲突、版本和实际依赖的证据。无关目录新增文件仅触发重判，不凭整包摘要变化拒绝所有追更。依赖人工确认时仍须满足原有整目录快照要求。精确目标必须唯一，禁止换成下一名。自动点播可在未产生保存意图前按原预算继续检查其他候选。
5. 复用 [QuarkDrive.prepare_save](../../../apps/server/src/quark_vod/engine/drives/providers/quark_drive.py#L543) 等驱动的原父目录复读和主账号核对，比较精确对象与最新禁用状态。复核通过之前不能调用 `ensure_root`、`mkdir` 或 `submit_save`。由 [SaveConfirmation](../../../apps/server/src/quark_vod/engine/transfer/transfer_confirmation.py#L120) 按原顺序绑定目标、持久化意图、单文件提交、核对任务和目标，保留事务比较和清理队列。
6. 转存成功与入口就绪分别报告。保留 [Playback._finish_owned](../../../apps/server/src/quark_vod/application/playback/coordinator.py#L232) 对可读性与 STRM 的检查。`selected_file` 仍是检查阶段的来源提示，不能当作已转存或绑定精确文件的凭据。`ready`、`preserved`、播放访问、解码和终端实播分开验收。

### 5.3 各入口的改动清单

| 入口 | 具体接入要求 |
| --- | --- |
| [影院查包与入库](../../../apps/server/src/quark_vod/application/cinema/sources.py#L546) | `_inspect` 的 600 秒检查缓存只用于预览。`list_source_files` 固定文件签名。`jobs._do_add` 和 `gateway` 交接选择依据。心愿单复用同一入库流程 |
| [播放与预热](../../../apps/server/src/quark_vod/application/playback/resolution.py#L133) | 查已保存、未决任务、单集锁、最多 4 个同季粘性源，再进入快搜和深搜。`last_match_resolution` 是线程本地兼容信息，正式结果随调用显式返回。区分待确认与无媒体 |
| [审计](../../../apps/server/src/quark_vod/workers/maintenance/auditor.py#L140) 与 [追更](../../../apps/server/src/quark_vod/engine/matching/source_selection.py#L357) | 整季共用目录索引，每集单独判定。仅在完整搜索、完整检查、没有未决证据时写 `no_source`。`not_found` 只用于已完整证实的目标缺失。身份未决、冲突、超时均不能据此撤销人工锁或拉黑分享 |
| [季占位](../../../apps/server/src/quark_vod/application/cinema/library.py#L205) 与 [综艺](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/programme_updates.py#L261) | 分离判断与偏好排序，复用已通过的逐集文件集合，保持目录轨道。临时综艺仅按原有历史、日期和分段验证建立本地占位，无云写 |
| [画质升级](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/vod_automation.py#L879) | 预选补齐 `share_title` 和同一组版本、尺寸证据，避免预选和换源复核输入不同。继续保护用户指定版本与设备兼容性 |
| [同盘换源](../../../apps/server/src/quark_vod/engine/transfer/replacement.py#L265) | 预检固定精确文件，选择分享时也要固定实际命中的文件。日志保留原请求与实际选择的区别。接续遵守旧日志、独立候选、入口回读、事务发布和旧源保护 |
| [隔离恢复](../../../apps/server/src/quark_vod/engine/transfer/transfer_recovery.py#L77) | 仅管理员明确接受重复风险后，允许在原协议中为新候选重验源。旧意图接续不依赖短期快照，旧任务、旧目录和原恢复日志不清除 |

## 6. 让用户和维护者看到同一个原因

保留现有 HTTP 路由和主要状态，按能力追加字段。[share_profile.public_summary](../../../apps/server/src/quark_vod/engine/quality/share_profile.py#L302) 和文件树现在只输出部分判断信息，文件树还会按路径合并查找。应在服务端按 `file_key` 对应文件，公开层通过白名单返回原因和建议动作。相同路径出现多个对象时不能用最后一个覆盖前一个。

### 6.1 查包界面

保留“一键智能点播”和“查包内”。在匹配列表旁显示未决数量，点开能看到是哪一段名称尚未解释、是否有其他已确认版本。以下为身份与技术标签两项改造都通过验收后，原包在默认版本下的预期展示。

| 文件提示 | 状态 | 用户能看到的依据和动作 |
| --- | --- | --- |
| AMZN · 1080P · 6.17 GiB | 可选 | 英文原名、2026 年和作品目录相符。可选择此文件 |
| iTunes · 3832×1600 · 16.17 GiB | 默认版本可选 | 英文原名和年份相符，文件名标注 2160p，网盘尺寸按现有规则显示 2K。保留真实版本限制 |
| 人工中字 · 2.0版本 · 3.04 GiB | 待确认 | 无片名且版本不清楚。打开文件预览，核对后单独确认 |

[useCinema.smartPlay](../../../apps/admin/src/pages/cinema/useCinema.ts) 当前在批量可用时取首个满足 `isSmartReady` 的候选，未启用批量时可取第一项提交。建议调整为优先复用已保存记录，其余只从服务端标记可自动选择的候选中决策。现有首批 5 个、最多 3 轮和一次深搜的边界不扩大。旧客户端即使提交未查包的分享，后端仍须严格检查。用户点选精确文件时不触发自动改选。保持任务轮询、页面切换的 generation、取消、单项刷新版本及 `pollError` 隔离。

### 6.2 API 与诊断

建议查包继续返回 `state`、`match_count`、`summary` 和 `tree`。新增字段只提供安全摘要，下面是有可用版本同时有未决版本的响应片段。示例对应仅恢复原名、尚未启用新平台识别的阶段。

```json
{
  "state": "matched",
  "match_count": 1,
  "coverage": "complete",
  "can_auto_select": true,
  "pending_count": 2,
  "reasons": [
    {"code": "unknown_platform", "count": 1},
    {"code": "ambiguous_edition", "count": 1}
  ]
}
```

| 拟增加的原因码 | 反馈与下一步 |
| --- | --- |
| `context_incomplete` / `metadata_conflict` | 缺少核验所需别名，或 TMDB 与 NFO 矛盾。先刷新资料或核对片目，禁止改用相似标题 |
| `unknown_platform` / `ambiguous_edition` | 显示短片段和已确认依据。提供解析建议或单文件确认，明确冲突不开放确认 |
| `multiple_unproven_features` | 显示多个未明正片及各自理由，允许逐文件预览 |
| `inventory_incomplete` / `selection_stale` | 标出未扫完或所选文件已变化。重新查包，保留用户原选择提示 |
| `identity_conflict` / `target_missing` | 说明年份、季集、版本或确实缺集。可返回候选列表 |
| `save_unconfirmed` | 明示已有保存意图，进入原任务核验，禁用再次提交 |

- 浏览器 `/cinema/add`、`/cinema/replace` 保持异步接单。受理成功与业务结果分开，疑点通过 `/cinema/job` 返回 `phase`、`reason_code`、`next_action`。旧客户端仍能读取 `state` 和中文 `message`。维持现有四步进度，身份未决停在“核验匹配”。
- 管理 `resolve/replace` 兼容已有错误字段，先追加 `reason_code` 和 `phase`，在 [gateway](../../../apps/server/src/quark_vod/application/cinema/gateway.py#L99) 解析时保留它们。对明确协商新协议的调用方，过期或变更用 HTTP 409，确定性不兼容用 422，暂不可用用 503。旧调用方保留原状态码。换源与恢复的已有专用错误优先。
- 在 [transfer_audit](../../../apps/server/src/quark_vod/engine/transfer/transfer_audit.py) 的原有阶段上记录受限原因码、规则版本、匿名关联号和必要计数。[影院收据](../../../apps/server/src/quark_vod/application/cinema/receipts.py) 保留可恢复的失败原因。日志不记录分享链接、文件 ID、文件名全文、私密路径、模型原始响应或令牌。现有审计上限与轮换保持有界。
- 用同一关联号区分“搜索零候选、枚举失败、未决、冲突、选择变化、保存结果未知、入口未就绪”。`TransferFailed` 的通用描述只作兜底。失败原因不能靠客户端从字符串重新推测。

## 7. 实施顺序与回滚

| 批次 | 交付内容 | 可独立判定的完成条件 |
| --- | --- | --- |
| A 先恢复作品资料 | 新增真实位置解析、统一标题比较、`WorkContext` 组装和关键失败原因。保留数据库与文件原值 | 无 AI 的原包英文 1080P 在门户、后台、精确复选均通过。错误电影年份、相互冲突的 ID 和不唯一目录不得合并。复核 227 个目录对照 |
| B 修正判定顺序 | 全包先判、文件后选，结构化返回多片疑点。统一 `coverage`、过期选择和完整性语义 | 单文件视图不能扩大合格文件集合。截断不证明唯一，`-Part2` 拦截，可信父目录多版本保留 |
| C 交接和复核 | 短期选择快照，接入 add、replace、`/play`、预热、追更、审计、画质升级和恢复边界。收据与 UI 显示原因 | 跨进程同一文件一致，变更和撤销时零提交。崩溃重启、重复点击和未决云写不产生第二次提交 |
| D 改进文件名解析 | 结构化标签、声道、平台、未知片段、分支原因。拆分逐文件判定与画质排序。先离线和影子对照 | 本例平台与声道通过，版本未明保留确认。电影与剧集分段反例全部通过，新增命中逐项审阅 |
| E 受控语义补充 | 有界低分补查、未决文件建议、缓存隔离与人工记忆。默认保持现有 AI 开关，新增模型解释先只提示 | 禁用、超时、乱序、无效输出均不影响已确认版本。陌生样本和反例达标后再决定是否扩大自动范围 |

这些批次是建议的开发与验收顺序。A 可独立解决此次身份丢失，B 先于任何扩大自动匹配范围的改动。C 和 D 在冻结逐文件结果协议后可以分别验证。首期不增加新服务、独立调度器、数据库迁移或全库重写任务。

**版本兼容。** 使用独立的解释策略版本标记影子结果。修改正式绑定的身份语义时，将现行 `PARSER_VERSION=3` 升为下一版本，按现有契约让不兼容的旧确认进入重新预览。先统计影响并明确告知，保留原确认数据和撤销能力，禁止静默改写或批量认领。文件标签解析与质量排序单独标版本，单纯排序变化不使所有人工确认失效。旧版与新版的决定缓存必须隔离。

**切换。** 先用相同目录清单离线对照。线上影子阶段只复用现有请求已经读到的材料，不额外搜源、调用模型、请求网盘或写业务状态。旧决策仍控制保存。随后先开放查包解释，再按电影、剧集与综艺依次启用，同一作品的查包和保存使用同一有效策略。API 和唯一 worker 同代切换，策略变化使未执行选择失效。

**回退。** 新增能力分别可停用。出现一次确认串片、硬冲突放行、替换用户选择、重复提交或未知任务被覆盖，立即停止新增自动选择，保留已保存文件和未决任务。先停新增策略，必要时按[现有恢复流程](../../user/unified-migration.md)切回同 schema 应用。保留最新主库、owner、驱动状态、换源日志和所有后续用户活动。回退前要核查旧解析器是否会重新接受不安全的历史确认或旧选择，存在风险时暂停相关新提交，继续原任务核对。

## 8. 验收矩阵与指标

### 8.1 固定回放输入

本轮只读实验可用第 1 节的公开片名、虚构文件 ID 和仿真目录重建。原分享目录为 `生化危机：爆发夜 .HDR&杜比视界(2026)4K`，其余样本以同名作品目录为主。构造时保留原包三个视频并存，默认版本、相同分类及年份。八份 AC3 样本有一份多一级带后缀的外层目录。测试在内存中依次构造门户资料、实际转存资料和单项对照，关闭 AI，不连接真实网盘。

| 现役程序的离线对照 | 12 条文件记录中的规则匹配数 | 能说明什么 |
| --- | ---: | --- |
| 模拟门户可信别名 | 2 | 原包英文 AMZN 版与另一份纯规格 AMZN 版通过 |
| 后台照常重建 | 1 | 丢失英文原名后仅纯规格版通过 |
| 后台仅补 `Resident Evil` | 2 | 恢复身份资料即可消除本例两端差异 |
| 在上一行基础上，仅在内存副本移除 `iTunes.` 和 `AC3` 后的 `2.0` | 11 | 隔离出两种技术片段的影响。未明“2.0版本”仍然被保留 |

每次都用原清单范围和精确文件选择，末行仅改内存中的文件名与相对路径作归因。**11/12 只说明删除这两类片段后，现役规则多识别了 9 条记录。** 其中 8 条属于同一种命名，无法推算新方案的准确率。规则能解释名称、视频确属该作品、文件可读和终端成功播放需要不同证据。面向开源仓库的测试只固化脱敏样本，不归档真实链接、目录地址、账号或缓存库。

### 8.2 必须覆盖的正反例

| 验收组 | 测试输入与断言 | 可扩展的现有测试 |
| --- | --- | --- |
| 作品资料 | 全半角、连续空白、零宽字符、真实路径与比较名差异、同名重拍、同键多目录、旧无年份目录、同名跨分类、缺 NFO。冲突不合并，不新增重复目录或 STRM 映射 | [搜索与别名](../../../tests/integration/test_search_recall_phase1.py)、[播放协调](../../../apps/server/tests/test_playback_coordinator.py) |
| 文件名 | 本例五类、未知新平台、`AC3 2.0` 与 `2.0版本`、`E05.1080p`、电影 `-Part2`、剧集 `E01.Part2`、数字片名、错误年份、剪辑版、花絮、其他片名尾注。冲突样本在有绑定时也须通过冲突检查 | [资源身份](../../../apps/server/tests/test_source_identity_resolution.py)、[匹配修复](../../../apps/server/tests/test_source_match_and_search_audit_fixes.py) |
| 全包与选择 | 精确选择结果必须是完整合格集合的子集。调换文件顺序、添无关文件、同名不同 ID、同 ID 不同路径、同级新增可能正片、跨季裁剪、分页截断、无匹配与未知并存 | [分享与递归](../../../apps/server/tests/test_share_profile_and_recursion.py)、[选片](../../../apps/server/tests/test_source_selection.py) |
| 剧集与综艺 | 一至多季、S00、绝对编号、76 集中英连写、拆包补集、官方上下段与日期冲突、临时节目回填，不自动猜集号或整季转存 | [剧集判断](../../../apps/server/tests/test_source_engine.py)、[同季一致性](../../../apps/server/tests/test_season_consistency_and_populate.py)、[综艺](../../../apps/server/tests/test_variety_episode_identity.py) |
| 模型与记忆 | 关闭 AI、503、超时、伪造索引、恶意文件名、高分错片、一个已匹配和一个待确认、撤销后复选、账号或驱动代次变化、跨进程重开。模型单独不能改变硬冲突 | [身份 AI](../../../apps/server/tests/test_source_identity_ai.py)、[确认 API](../../../apps/server/tests/test_source_identity_api.py) |
| 写入与恢复 | 预览后改名、移位、换大小、撤销确认、并发点击不同版本、重启、响应丢失、旧日志、同盘换源、跨盘拒绝、未知提交。用假驱动计数，复核失败时建目录和提交均为 0，未知任务接续新增提交为 0 | [转存](../../../apps/server/tests/test_transfer_evolution.py)、[换源](../../../apps/server/tests/test_source_replacement.py)、[隔离恢复](../../../apps/server/tests/test_transfer_recovery.py)、[多盘](../../../apps/server/tests/test_multi_drive_service.py) |
| 端到端交互 | 覆盖 `sources → inspect-batch/files → add → job`、换源、无批量能力回退、`/play`、worker、过期句柄、静默刷新、切季中迟到回复，验证同一文件和同一原因 | [影院流程](../../../apps/admin/test/cinema-flow.test.tsx)、[身份界面](../../../tests/e2e/verify_source_identity_ui.py)、[入库协调](../../../apps/server/tests/host_integration_cases/test_portal_add_coordination.py) |

建议新增贯通测试 `apps/server/tests/test_source_selection_consistency.py`。用同一份固定输入，比较门户、worker、预热、换源预检和保存前复选的 `(作品、年份、季集、版本、文件签名、决定、原因)`。同条件下合格集合必须一致，偏好排序可不同。对模型不可用、只读模式和有限元数据单列预期差异。每个修复都要同时有“以前拒绝、现在可确认”和“仍须拒绝”的样本。

### 8.3 上线判据

1. **先有可信答案。** 对样本分别标注“可以自动选”“需人确认”“明确冲突”，保留不确定样本。按作品、分享来源和命名模板去重分组，同一转发链不跨开发集和保留集。保留一批从未进入词典的模板，专测陌生命名。
2. **双版本同输入。** 复用 [library_source_audit.py](../../../tools/library_source_audit.py#L330) 的离线清单和 [compare](../../../tools/library_source_audit.py#L703)。现有工具按作品和季汇总，主要核验默认版本。扩展报告到版本、文件签名、人工与自动、阶段和原因，补上前后台精确复选对照。缓存缺失、样本缺失、扫描未完独立计数，不能从分母删掉。
3. **报告正确性。** 错选率按已复核的自动选片中错误选择数计算，正确召回率按有可自动判定真值的目标中找回正确文件的目标数计算。另报未决率、冲突放行数、前后台结论不一致数、模型新增正确命中与新增错误数。分母为零写“未测”。全部已标注硬冲突误放、精确选择漂移、未决重提和无授权云写均须为 0。旧的正确匹配不能无解释丢失，变更项逐个复核。
4. **报告成本。** 分开记录冷暖缓存、规则用时 p50/p95、首个可选候选耗时、严格枚举次数、模型调用次数和内存峰值。建议确定性路径的 p95 相对基线增幅不超过 10%，提交阶段网络开销单列，不能以跳过复查换性能。按本机 API 256 MiB、worker 512 MiB 分别压测。沿用目录索引 8 份、总名称 12,000 个上限，文件证据只保存有界摘要。参数超限应给出未完成原因。
5. **分别验收。** 本地单测、离线对照、安装态 API 与 worker、浏览器交互通过后，再按授权验证真实单文件保存、入口回读、媒体短读、终端播放和自然追更。任何一项未验证都单独标记。本提案只包含现役代码分析和离线对照。
