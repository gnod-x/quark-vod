# Jellyfin2 Web 功能覆盖矩阵

本矩阵按最终注册表核对：**28项能力目录、21个固定工作台操作**。
这是代码入口/适配/验证边界清单，不是生产启用清单。实时能力目录另外返回稳定依赖标识、配置说明、状态、操作范围和验证边界。`available`表示代码有对应适配，`enabled`和`status`说明当前配置门槛；依赖清单不探测外部服务健康，最终能否执行以本次`preview.executable`为准。已有业务页面不重复包装为新operation；第三方插件及宿主服务以明确集成入口呈现；`last_verified`不伪造真实设备结果。

## 能力入口与引擎

| feature_id / 能力 | 页面入口 | 对接实现 | 证据与边界 |
| --- | --- | --- | --- |
| `cinema` 作品点播、多版本与换源 | `#cinema` | cinema API、原点播/精确文件/版本/换源引擎 | cinema/wiring/unified UI；真实云转存与设备播放待生产验收 |
| `subscription` 作品订阅与连载追更 | `#staging` | cinema订阅/airing_chase；calendar_backfill | calendar真实SQLite/CAS；追更保留原保护，不自动开启计划 |
| `quality_upgrade` 画质升级 | `#automation` | 原quality_upgrade任务，手动单次/计划设置 | 原host integration + automation；真实搜源/网盘写未执行 |
| `identity` 识别记忆与NFO季集校准 | `#enhance` | nfo_identity；memory GET/PUT/DELETE；原文件名规则 | workbench/preferences/live；记忆仅未来识别，不批量改旧片库 |
| `metadata_audit` NFO、图片与字幕缺失检查 | `#tools` | work_audit与作品详情diagnostics | 真实NFO/字幕/图片fixture；只读报告不等补图 |
| `ai_plot` AI剧情、看点与标签 | `#automation` | night_plot复用原AI夜间单阶段 | legacy/host tests；真实模型与内容质量未联网验收 |
| `artwork` 海报、分集图与图片补全 | `#automation` | night_artwork复用原缺图阶段/Jellyfin provider | legacy/host tests；API接受不等图片/客户端最终可用 |
| `people` 演职员知识、角色与头像治理 | `#automation` | night_people、inspect、governance、avatar、orphan实体/文件、reconcile | legacy/People images真实合成SQLite/文件与HTTP；unknown不重发；真实JF写未执行 |
| `subtitle_sidecar` 中文字幕侧车恢复 | `#transfers` | 原精确文件转存时自动恢复侧车 | 原transfer/subtitle回归；不新增任意URL下载入口 |
| `subtitle_extract` MKV Range字幕提取 | `#tools` | subtitle_extract精确宿主只读源/EBML/Cues | 真实合成MKV、长对白/恶意read；真实片源/解码未验收 |
| `subtitle_convert` ASS/SSA转SRT | `#tools` | subtitle_convert ASS/SSA生成SRT | 真实文本/原子侧车/live；样式与绘图不进入SRT |
| `subtitle_clean` 字幕广告清理 | `#tools` | subtitle_clean高置信规则；night_subtitle_ai单阶段 | 时间轴/属性/live；规则与AI路径明确分开 |
| `skip` 片头片尾规则与AniSkip | `#tools` | skip_rule/skip_aniskip；规则/intents读取与只读reconcile | 真实本地HTTP/插件DTO；真实Intro Skipper/AniSkip联网未验收 |
| `danmaku` 弹幕插件适配 | `#configuration` | settings同源宿主入口，Jellyfin侧第三方插件 | 链接/缺配置UI测试；第三方插件及设备能力不冒充自研或已验证 |
| `playback` 播放包装、Range与预取诊断 | `#tools` | 原/clean /media /play，wrapper与prefetch；work_audit | 原Range/资源限额/wrapper回归；QSV/真实解码和客户端未执行 |
| `quota` 空间配额、到期和保护 | `#lifecycle` | 原lifecycle/expiry/protection管理页与受保护引擎 | 原cleanup/protection回归；不清回收站，不跳过未知保护 |
| `pin` 置顶与保留策略 | `#transfers` | 原transfer pin/保留策略 | 原API/保护回归；不以预热/日历回填覆盖用户pin |
| `audit_selfheal` 巡检与STRM自愈 | `#automation` | work_audit；night_playback_selfheal/night_source_audit | host results/legacy；partial不推进完成水位，unknown停写 |
| `automation` 任务队列、进度与安全取消 | `#automation` | 共享automation队列/详情/events/cancel | automation/queue/legacy/live；最多2槽，无第二scheduler |
| `models` AI模型与推理配置 | `#automation` | 原automation revision AI模型/主备/推理设置 | 原automation/installed；密钥仅显式环境/文件，真实模型未调用 |
| `sources` 搜索节点与源健康 | `#sources` | 原search registry/健康/重载管理页 | 原plugin/search/API/UI；生产私人源未复制 |
| `notifications` 通知与投递记录 | `#notifications` | 原通知设置/测试/投递记录 | 原notification/API/UI；合成消息，不发送给真实用户 |
| `rss` RSS影视推荐 | `#automation、#configuration` | 原rss_subscriber + workbench settings | 原host/preferences；allowlist公开feed，次任务生效 |
| `douban` 豆瓣片单同步 | `#automation、#configuration` | 原douban_watchlist_sync + settings | 原host/preferences；官方公开feed，保存不立即同步 |
| `wishlist` 心愿单机器人 | `#automation、#configuration` | 原wishlist_bot + 接收者/corp配置 | 原host/preferences；机器人密钥/真实Webhook仍宿主配置 |
| `iptv` IPTV、TVBox与EPG | `#configuration` | settings同源宿主入口；独立IPTV/TVBox/EPG服务 | 链接/缺配置UI测试；不重复实现第三方协议/设备服务 |
| `auto_sync` 旧Jellyfin传统影院同步（退役） | `#automation` | 兼容目录保留退役状态，多层拒绝执行/启用 | automation/API/UI/宿主补丁回归；不恢复旧Jellyfin |
| `operation_metadata_orphan_cleanup` 预览并清理孤儿海报/剧照 | `#tools` | metadata_orphan_cleanup完整引用/frozen候选删除 | metadata/外部根回归；显式映射、>=100样本、Completed+Idle |

## 固定操作及范围

所有操作遵守preview→run→共享worker→detail/events；变更范围只取服务端冻结快照。
可取消为合作取消，不能回滚已经确认的条目。全局指显式global对象，不接受浏览器路径。

| operation_id | 名称 | 范围 | 默认执行条件 |
| --- | --- | --- | --- |
| `work_audit` | 元数据、字幕、图片与播放保护检查 | work/season/episode | 只读；无需维护写开关 |
| `nfo_identity` | 校准现有NFO季集身份 | work/season/episode | 执行需启用维护与Jellyfin保护，并核验会话/收藏/未完播/保存intent |
| `subtitle_clean` | 清理字幕明确导流广告（不调用AI） | work/season/episode | 执行需启用维护与Jellyfin保护，并核验会话/收藏/未完播/保存intent |
| `subtitle_convert` | ASS/SSA转换为SRT侧车 | work/season/episode | 执行需启用维护与Jellyfin保护，并核验会话/收藏/未完播/保存intent |
| `calendar_backfill` | 补齐已入库剧集的追更日历 | global | TMDB凭据尚未显式配置；不会查询或自动新增日历 |
| `skip_aniskip` | 按已确认MAL编号导入AniSkip | season/episode | 按所选季与人工确认的MAL编号只读查询AniSkip；不使用标题猜测匹配 |
| `subtitle_extract` | 提取MKV内封中文字幕（精确宿主源） | episode | 需显式VOD_WORKBENCH_MKV_ENABLED=1与精确只读宿主挂载；预览不读取媒体正文 |
| `skip_rule` | 预览并应用片头片尾规则 | work/season/episode | 通过Intro Skipper受控API写入；默认关闭，规则带revision和持久intent |
| `metadata_orphan_cleanup` | 预览并清理孤儿海报/剧照 | global | 仅处理显式映射metadata/library；People外部引用须明确映射，扫描必须完成且空闲 |
| `people_orphan_images` | 清理未引用头像与人物元数据文件 | global | 完整读取人物与图片引用；仅删已知且未被引用的人物文件，未知姓名保留 |
| `night_plot` | AI剧情与标签单次维护 | global | Jellyfin2保护集成或凭据未配置；维护写入开关关闭；人工阶段写入开关 VOD_WEB_NIGHT_STAGE_ENABLED 关闭；Jellyfin2只读保护数据库不可用；AI模型或显式密钥未配置 |
| `night_people` | AI演职员百科单次补全 | global | Jellyfin2保护集成或凭据未配置；维护写入开关关闭；人工阶段写入开关 VOD_WEB_NIGHT_STAGE_ENABLED 关闭；Jellyfin2只读保护数据库不可用；AI模型或显式密钥未配置 |
| `night_subtitle_ai` | AI字幕广告单次复核 | global | Jellyfin2保护集成或凭据未配置；维护写入开关关闭；人工阶段写入开关 VOD_WEB_NIGHT_STAGE_ENABLED 关闭；Jellyfin2只读保护数据库不可用；AI模型或显式密钥未配置 |
| `night_artwork` | 缺失海报与分集图片补全 | global | Jellyfin2保护集成或凭据未配置；维护写入开关关闭；人工阶段写入开关 VOD_WEB_NIGHT_STAGE_ENABLED 关闭；Jellyfin2只读保护数据库不可用 |
| `night_playback_selfheal` | 昨日播放异常单次自愈 | global | Jellyfin2保护集成或凭据未配置；维护写入开关关闭；人工阶段写入开关 VOD_WEB_NIGHT_STAGE_ENABLED 关闭；Jellyfin2只读保护数据库不可用 |
| `night_source_audit` | 精确源与锁源单次巡检 | global | Jellyfin2保护集成或凭据未配置；维护写入开关关闭；人工阶段写入开关 VOD_WEB_NIGHT_STAGE_ENABLED 关闭；Jellyfin2只读保护数据库不可用 |
| `people_inspect` | 只读演职员角色与头像检查 | global | Jellyfin2保护集成或凭据未配置 |
| `people_governance` | 仅通过Jellyfin2 API清理明确幕后角色映射 | global | Jellyfin2保护集成或凭据未配置；维护写入开关关闭；人工人员写入开关 VOD_WEB_PEOPLE_WRITE_ENABLED 关闭；Jellyfin2只读保护数据库不可用 |
| `people_avatar_recover` | 提交缺失演员头像刷新（可指定预览中的单人ID） | global | Jellyfin2保护集成或凭据未配置；维护写入开关关闭；人工人员写入开关 VOD_WEB_PEOPLE_WRITE_ENABLED 关闭；Jellyfin2只读保护数据库不可用 |
| `people_orphan_entities` | 注销精确未引用Person实体（保留所有头像文件） | global | Jellyfin2保护集成或凭据未配置；维护写入开关关闭；人工Person实体清理开关 VOD_WEB_PEOPLE_CLEANUP_ENABLED 关闭；Jellyfin2只读保护数据库不可用 |
| `people_reconcile` | 只读核验未确认人员写入收据（不重发写请求） | global | Jellyfin2保护集成或凭据未配置 |

## 配置、保护与验收

- 所有新破坏性适配默认关闭：maintenance/Jellyfin保护外，再按操作显式启用
  VOD_WORKBENCH_MKV_ENABLED、VOD_WORKBENCH_ANISKIP_ENABLED、
  INTRO_SKIPPER_WRITE_ENABLED、VOD_WORKBENCH_METADATA_CLEANUP_ENABLED、
  VOD_WEB_NIGHT_STAGE_ENABLED、VOD_WEB_PEOPLE_WRITE_ENABLED或
  VOD_WEB_PEOPLE_CLEANUP_ENABLED。不同开关不能互相替代。
- People磁盘清理另要求VOD_WORKBENCH_PEOPLE_IMAGES_DIR/PREFIX与完整external_roots
  精确匹配；只删已知且无活跃引用姓名下jpg/jpeg/png/webp/nfo，未知姓名与其他文件保留。
  至少100活跃人名及100实际图片引用；不注销Person实体或删除目录。
- 业务库schema3不变；Jellyfin SQLite只读、WAL-aware，不直接写实体/观看状态。
  本地文本原子写保留owner/mode/ACL/xattr；候选变化、引用变化、播放保护未知即拒绝。
- 任务总计划、单任务计划和人工单次是分离开关。使用页面不恢复暂停的夜间计划。
- 本轮完整离线矩阵、浏览器和实际API/worker验收的精确结果见
  [验收指南](../archive/verification/jellyfin2-web-acceptance.md)；阶段协议见
  [人工阶段](workbench-manual-stages.md)，本地/媒体边界见
  [操作契约](workbench-operations.md)，配置与记忆见
  [设置契约](workbench-preferences.md)。
- one仅有合成媒体/账号/数据库。真实AI、网盘保存/删除、生产Jellyfin写入、
  QSV/视频解码、IPTV/弹幕设备及最终Hub生产代理均未在本轮连接执行。
