# 同季锁源与零空间占位

剧集播放优先复用本季已选的分享、画质档位和目录轨道。只有当前播放集发生云端转存，其余已播出且在分享中严格匹配的集数可生成本地 STRM/NFO 占位；占位不占夸克空间，首次点播仍需核验并转存。电影不执行整季同步。主库版本与迁移见[状态库](../architecture/storage.md#状态协调与数据库边界)。

## 来源与轨道选择

`engine/matching/season_preferences.py` 按分类、规范片名/年份、季和版本保存偏好。数据位于 `DATA_DIR/season_preferences.json`，文件为当前用户所有的单硬链接 `0600` 普通文件；目录链、数据文件和锁文件拒绝符号链接，写入经过跨进程锁、原子替换与 fsync，最多保留 2000 项。查询不存在的文件不会创建数据或锁文件，不保存 Cookie、stoken 或分享文件 token。同名不同年份隔离，年份缺省且有歧义时不猜选。

来源分为 `manual`、`replace` 和 `auto`。用户在混包中精确选择 1080P 文件时，先在所有当前集候选中找到其 fid，再确定画质与目录轨道，之后按该偏好排序其它集；4K 文件不能覆盖用户选择。偏好只影响已通过作品、年份、季集、版本校验的文件排名，不放宽身份门禁。画质提示仍为 `verified=false`，不等于解码实测。

播放协调器先恢复未决 save intent、复用已有有效单集锁，再尝试有效季偏好与历史同季来源；同源缺集后才搜索其它候选。跨分享也传递画质偏好，混包预览与实际转存使用相同的档位排序。实际已选文件路径优先于画像缓存，缓存只在缺少路径时兜底。

自动播放不覆盖仍有效的人工/换源偏好；有效的 auto 4K 主源临时缺一集而跨源降为 1080P 时，也保留原 4K 主源供下一集优先尝试。同源偏好更新、高清升级或原源已拉黑时可更新。分享比较使用 `canonical_share()`，等价的 `?pwd=` 与 `#pwd=` 写法不会被误判成不同源。

同季粘性候选最多保留四个不同分享（含优先季偏好），历史来源查询默认最多四个；点播最多尝试四个，完整画像证明缺当前集时跳过，截断画像不能证明缺集。单季拆包逐集保存实际命中的 best_share_url：主包只有 E01–E02 时继续查找 E03–E04 的补齐包，不把未命中集绑定到主包。自动补齐使用较低画质时仍保留有效高清主包偏好。

老库没有偏好文件时，从有效 `source_audits` 与 `done` 转存记录获取同作品/季/版本来源。候选排序先把完整证实失效、仅压缩包、无媒体或缺当前集的分享沉底，季锁不能压过可匹配候选；截断零匹配不证明缺集。已保存文件仍优先复用。

## 占位、审计与换源

`_sync_season_entries()` 只处理 TMDB 确认已播出、且分享中存在严格匹配视频的集数。沿用现有 `/pending` 入口与 STRM 映射，缺失元数据才补写，既有 live/pending 文件保持原字节；不因占位同步触发整季转存或预热。其它分享中已完成转存的单集保留原审计，分享路径不能越出片库或经过符号链接。同步后只请求该作品的 Jellyfin 刷新。

批量审计 `preserve_manual=True` 的规则为：同源有效检查刷新 `checked_at` 与真实 `is_4k`，继续保留 `selected_file`；完整枚举明确 `not_found` 时允许解除该单集锁；其它分享或 `no_source` 不能覆盖仍有效的人工锁。换源同步只枚举分享实际集号与已有 STRM 集号的并集，限制为 1–10000、最多 500 集，不再盲扫 1–500。

## 管理 API

所有操作沿用管理 Bearer 鉴权与服务端候选 token，不接受任意分享 URL、路径或命令。

| 接口 | 请求 / 返回 | 行为 |
| --- | --- | --- |
| `POST /api/admin/cinema/catalogue` | 原有作品、季、版本；每集增加 `saved`、`in_library`、`strm_state`、`locked_tier`，剧集增加 `season_lock` | `strm_state` 为 `live/pending/none`；`saved` 来自完成转存记录，`in_library` 来自片库范围内已有 STRM 文件或已保存状态 |
| `POST /api/admin/cinema/sources` | 原请求；候选增加 `season_locked` | `sources` 的“本季锁源”标记去重 |
| `POST /api/admin/cinema/populate-season` | `{token}` | 同步本季有效占位与锁源；返回 `populated_count`、`locked_count`、匹配/新增集号、`preferred_tier` 等；没有匹配时明确失败 |
| `POST /api/admin/cinema/replace` | `{token, reason, apply_season?}` | `apply_season` 必须为布尔值，省略时兼容旧调用、仅换当前集；剧集显式 true 时同步其它未转存集并补占位 |
| `GET /api/admin/cinema/job` | 原 `id`；可含 `season_sync` | 同步结果含新增占位数、锁定数与画质；任务 ready 后前端静默刷新片目 |

`season_lock` 包含 `has_lock`、分享名称/链接、`preferred_tier`、`quality_label`、`dir_prefix`、来源、锁定/入库/转存/已播集数和更新时间。已拉黑偏好不作为有效锁；老库回退的来源标记为 `audit` 或 `transfer`，历史 4K 可显示 `4k`，其它历史档位保守为 `unknown`。单集审计同源且偏好精确时返回精确 `locked_tier`，否则保留历史 `4k/hd/空串` 口径。

## WebUI V4

选集区 `#cinemaSeasonLock` 显示画质、入库/已播与转存数及来源轨道；来源长文本省略。选集保留 `aria-pressed`，实心点为已转存、空心点为已入库待点播，无标记为未入库；文字标签、title 和图例同步解释状态，未播集保持禁用。

候选“更多”和 `#cinemaFiles` 顶部提供“仅入库本季占位”，复用同步 operation 门禁。`#cinemaReplacement` 的完整可点击标签包裹 `#cinemaApplySeason`；剧集每次打开默认勾选，取消勾选发送 false，仍保留原危险确认与焦点回退。旧 fixture 缺少新字段时兼容显示。

任务首次转为 ready，以及占位同步成功后，使用独立 `cinema:catalogue-refresh` 序列刷新片目。仅在作品、媒体类型、季、版本和 generation 均未变化时应用；刷新不会清空候选、job 或播放器，失败静默保留原任务状态。它与主动切作品/季集时卸载旧播放器的行为分别处理。

## 回归入口

- `apps/server/tests/test_search_recall_ticket_b.py`：双包 E01–E04 审计与点播、四个粘性包、高清主包偏好保留。
- `apps/server/tests/test_season_consistency_and_populate.py`：混包精确轨道、分享归一化、auto 高清保留、历史锁源、同源审计刷新/缺集解锁、真实集号枚举、占位与主库版本校验。
- `apps/admin/test/cinema-flow.test.tsx`：三态、季锁条、占位同步、换源勾选与 ready 静默刷新，兼容旧响应。
- `tests/e2e/verify_season_consistency_ui.py`：生产静态资源与 CSP，1440/1024/820/768/390/320px × 浅深主题；截图和 JSON 写入 `VOD_UI_EVIDENCE`。
- 原有 `verify_share_profile_ui.py`、`verify_ui_phase2.py`、`verify_mobile_ui.py`：画像、全站布局、手机/字体缩放及原生弹窗焦点回归。

前端使用隔离 Node 22 容器执行锁文件安装、类型/格式/构建/确定性检查及全量 Vitest，仓库不留依赖或中间构建目录。离线后端与合成浏览器通过仅证明本地回归，不代表真实账号云写或用户设备播放已经验证。
