# Round 3 播放资源与应用生命周期

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

本轮基线是 Round 2 完成后的工作树，包含尚未提交的改动。架构度量使用同一份 `arch_metrics.py`。部署方式、SQL schema 4、驱动运行树 schema 2、匹配器版本和外部 HTTP 协议保持原约定。

## 诊断与优先级

1. **播放资源活得比应用久。** 原 `api/__init__.py:4–7` 返回 `main.py:97` 的进程级应用。原 `application/playback/server.py:38–49` 在导入时分配客户端槽位、两组执行器和就绪缓存。原 `main.py:63–94` 启动扫描和自愈，退出只停止预取、字节预读并发出自愈停止信号，没有等待解析、预览、扫描和字幕任务退出。原 `prefetch.py:131–140` 的停止事件与队列跨启动共享。原 `server.py:126–136、695–725` 只清已有缓存，复核与写回之间可以穿插重置。独立旧树实测两次工厂调用返回同一对象，第二次进入生命周期预取线程未存活，退出后仍可接收新预约，在复核返回前重置可让旧地址重新进入就绪缓存。
2. **持久化与选源互为调用方。** [数据库模块](../../../apps/server/src/quark_vod/infrastructure/database/db.py#L31)有线程本地连接、迁移、转存读取、来源规范化和日历调度，共 1,286 行，48 个其他模块直接导入它。[第 246 行](../../../apps/server/src/quark_vod/infrastructure/database/db.py#L246)从搜索引擎取分享规范化函数，[搜索第 22 行](../../../apps/server/src/quark_vod/engine/search/panshare_matrix.py#L22)反向引入数据库，[第 994 行](../../../apps/server/src/quark_vod/engine/search/panshare_matrix.py#L994)查询失败来源。[日历查询](../../../apps/server/src/quark_vod/infrastructure/database/db.py#L1119)把连接交给上层调度算法。读侧依赖仍牵动搜索与工作流。
3. **进程级配置和外部调用仍缺少统一的所有者。** [运行配置](../../../apps/server/src/quark_vod/infrastructure/config/config.py#L470)仍更新多组全局值。驱动注册表（历史路径：`apps/server/src/quark_vod/engine/drives/drives.py#L241`）、账号池（历史路径：`apps/server/src/quark_vod/application/devices/quark_accounts.py#L217`）、[搜索注册表](../../../apps/server/src/quark_vod/engine/search/search_plugins.py#L438)仍独立管理共享状态。[搜索线程](../../../apps/server/src/quark_vod/engine/search/panshare_matrix.py#L75)与 [Jellyfin 刷新线程](../../../apps/server/src/quark_vod/integrations/strm/strm_manager.py#L86)均有独立生命周期。这些任务可能超出一次播放调用，播放退出保证只覆盖本轮明确持有的资源。
4. **影院与宿主集成相互编排。** [目录](../../../apps/server/src/quark_vod/application/cinema/catalog.py#L19)导入 `tmdb_populate`，后者[调用自动化](../../../apps/server/src/quark_vod/integrations/hometheater/tmdb_populate.py#L953)，[自动化](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/vod_automation.py#L409)又读影院目录。此环仍含 10 个模块。管理台 [useCinema.ts](../../../apps/admin/src/pages/cinema/useCinema.ts#L98)维护大量并行视图状态，[设备接口](../../../apps/server/src/quark_vod/api/client/client_api.py#L77)提供能力和已保存片库，尚不能执行 [PlaybackEngine](../../../contracts/v1/engine.ts#L83) 的准备、查询和打开操作。扩展设备能力须先定义独立的授权和操作收据。

选择第一项的依据是已复现的生命周期错误可以影响实际接单、播放地址和云端保存。明确所有者还能切断引擎热插拔、字幕调度、媒体清洗与命令行形成的依赖环。改动围绕播放链，保留原 SQL 写入边界和业务协议。

## 旧入口对照

历史审计链接指向本节以保留当时的观察。表中旧行号以 Round 2 末的代码为准，早期审计快照的行号可能不同。

| 原入口或资源 | 现实现及职责 |
| --- | --- |
| `quark_vod.main:app`、`quark_vod.api:create_app`、`server.py:746` | [main.create_app](../../../apps/server/src/quark_vod/main.py#L150) 每次构造应用，[lifespan](../../../apps/server/src/quark_vod/main.py#L53) 分配和回收资源。使用 `quark-vod serve` 或 `python -m quark_vod serve`，自管 Uvicorn 需 `quark_vod.main:create_app --factory --lifespan on --no-access-log` |
| `application/playback/server.py:38–136` | [Playback](../../../apps/server/src/quark_vod/application/playback/coordinator.py#L102) 持有本次应用或追更实例的资源。[PlaybackBackend](../../../apps/server/src/quark_vod/application/playback/backend.py#L50) 延迟登录、限制等待，复核驱动状态和代次 |
| `server.py:156–250、304–356` | [后端短读与归属](../../../apps/server/src/quark_vod/application/playback/backend.py#L129) 和 [已保存结果](../../../apps/server/src/quark_vod/application/playback/resolution.py#L102) 分开，驱动租约持续到实际读取或生成链接 |
| `server.py:357–652` | [就绪与激活](../../../apps/server/src/quark_vod/application/playback/coordinator.py#L203) 和 [单次解析](../../../apps/server/src/quark_vod/application/playback/resolution.py#L133)。冻结的 `Resolution` 只传本次所需的操作和资源 |
| `server.py:653–745` | [合并预约](../../../apps/server/src/quark_vod/application/playback/playback_jobs.py#L35)、[等待与复核](../../../apps/server/src/quark_vod/application/playback/coordinator.py#L262) 和 [预热](../../../apps/server/src/quark_vod/application/playback/coordinator.py#L353) |
| `workers/cleanup/cleaner.py`、`media_cache.cache`、全局流槽 | [HTTP 流处理](../../../apps/server/src/quark_vod/infrastructure/http/cleaner.py)、[分块读取](../../../apps/server/src/quark_vod/infrastructure/cache/media_cache.py) 和 [每实例媒体资源](../../../apps/server/src/quark_vod/application/playback/media.py#L99) |
| `transfer.py:697` 反向调度字幕、`drive_plugins.py:494` 回调全局重置 | [伴随字幕落盘](../../../apps/server/src/quark_vod/engine/transfer/companions.py)、[恢复执行器](../../../apps/server/src/quark_vod/application/playback/subtitles.py#L208)、[提交后失效](../../../apps/server/src/quark_vod/application/connections.py#L107) |

## 生存期与业务约束

- API 通过 [PlaybackDep](../../../apps/server/src/quark_vod/api/dependencies.py) 取得本次启动的实例，影院需要复用已保存结果时只注入远端存在性检查。追更[每轮创建一次](https://github.com/gnod-x/quark-vod/blob/2ce930781e50ec5c863353338224aec71e3c0dc6/apps/server/src/quark_vod/integrations/hometheater/vod_automation.py#L991)，不复用 API 的执行器。API 和 worker 共享数据库、持久意图、归属证据和文件锁。
- [关闭顺序](../../../apps/server/src/quark_vod/application/playback/coordinator.py#L127)先停止生产者，等待已接收的保存任务，再释放其依赖的预览、字幕、媒体、客户端。并发关闭等待相同的完成事件。新的请求不能加入关闭中的任务表。进程被强杀仍须通过原意图恢复。
- [配置快照](../../../apps/server/src/quark_vod/infrastructure/config/config.py#L427)不在 repr 展示凭据。[下载路由](../../../apps/server/src/quark_vod/infrastructure/http/download_http.py#L191)只带授权前缀与内外网映射。登录完成、能力探测、等待流槽、短读、激活与就绪写入均检查对应代次。重置不取消正在写入的云任务。旧代次也不能占用同键重提。新设置不会撤销已经发给外部播放器的地址。
- 相同 Work 合并前核对规范标题、季集和版本。保留既有身份核验先于画质排序、精确 fid、原账号和父目录回读、未知态停止重投、库锁到作品锁再到单个 STRM 锁的顺序。未改变删除授权、管理员鉴权、Cookie 同源校验、设备权限或只写凭据协议。
- [架构守护](../../../apps/server/tests/test_playback_architecture.py)检查导入图、相对与延迟导入、模块和类体内状态、默认参数、已退役入口和路由中分配资源的回潮。静态分析无法穷举反射、任意动态加载或插件内部行为。[生命周期回归](../../../apps/server/tests/test_playback_lifecycle.py)使用真实线程、事件、屏障、临时 SQLite 和合成上游。另有两项在驱动接单和保存返回时注入配置切换，检查没有提交或追加保存。
- 详细接线和容量见[播放生命周期](../../architecture/playback.md#播放生命周期)和[播放模式](../../architecture/playback.md#播放模式)。下一轮建议先隔离数据库读取与分享规范化，沿用 TransferLedger 的单写入边界。后续分别收拢搜索、账号池和宿主通知的运行状态。

## 架构度量

| 指标 | Round 2 | Round 3 |
| --- | ---: | ---: |
| Python 文件 / 行 | 192 / 49,816 | 199 / 50,518 |
| 超过 500 / 800 行的文件 | 28 / 13 | 28 / 13 |
| 函数内导入 | 475 | 435 |
| `global` 语句 | 30 | 25 |
| 逆向依赖计数 | 121 | 112 |
| engine 到 infrastructure | 111 | 114 |
| API 到 engine / infrastructure | 44 / 56 | 44 / 56 |
| 成环模块 / 非平凡强连通分量 | 75 / 2 | 55 / 4 |
| 各强连通分量大小 | 73、2 | 40、10、3、2 |
| 仅顶层导入成环 / 语法错误 | 0 / 0 | 0 / 0 |
| 播放包成环模块 / 函数内导入 / `global` | 5 / 32 / 5 | 0 / 0 / 0 |
| 播放包最长文件 | 754 | 439 |
| 管理台 / SDK 行数 | 12,634 / 390 | 12,634 / 390 |

强连通分量大小与播放包局部统计通过同一导入图与 AST 另算。原 73 节点环拆开后仍有四组独立环，最大组缩小 33 个模块。脚本按引用计数，engine 到 infrastructure 单列。新增 3 条引用来自引擎内字幕意图持久化和文件锁。生产代码净增 702 行，包含生命周期、并发检查及多行排版。

## 变更文件清单

按 Round 2 结束时的工作树比对，共 121 个路径。新增 12 个，修改 107 个，删除 2 个。测试迁移包括 ASGI 工厂、作用域明确的测试实例、注入点和审计脚本。原有测试函数全部保留。逐文件 AST 统计没有测试方法或断言数量下降，新增 36 个测试方法。断言计数只作为复核辅助，业务结果看实际回归。

### 新增

- `apps/server/src/quark_vod/` 下的 `__main__.py`
- `apps/server/src/quark_vod/api/` 下的 `dependencies.py`
- `apps/server/src/quark_vod/application/playback/` 下的 `backend.py`、`coordinator.py`、`media.py`、`resolution.py`
- `apps/server/src/quark_vod/domain/` 下的 `playback.py`
- `apps/server/src/quark_vod/engine/transfer/` 下的 `companions.py`
- `apps/server/src/quark_vod/infrastructure/http/` 下的 `cleaner.py`
- `apps/server/tests/` 下的 `test_playback_architecture.py`、`test_playback_lifecycle.py`
- `docs/` 下的 `architecture-round-3.md`

### 删除

- `apps/server/src/quark_vod/application/playback/` 下的 `server.py`
- `apps/server/src/quark_vod/workers/cleanup/` 下的 `cleaner.py`

### 修改

- 仓库根目录 下的 `CLAUDE.md`、`CROSS_PLATFORM_PLAN.md`
- `apps/server/` 下的 `README.md`
- `apps/server/src/quark_vod/api/` 下的 `__init__.py`
- `apps/server/src/quark_vod/api/admin/` 下的 `cinema_api.py`、`operations_api.py`、`settings_api.py`、`transfer_admin_api.py`
- `apps/server/src/quark_vod/api/media/` 下的 `media_api.py`
- `apps/server/src/quark_vod/application/cinema/` 下的 `sources.py`
- `apps/server/src/quark_vod/application/` 下的 `connections.py`
- `apps/server/src/quark_vod/application/playback/` 下的 `media_probe.py`、`playback_candidates.py`、`playback_jobs.py`、`prefetch.py`、`subtitles.py`
- `apps/server/src/quark_vod/` 下的 `cli.py`、`main.py`
- `apps/server/src/quark_vod/engine/drives/` 下的 `drive_owners.py`、`drive_plugins.py`
- `apps/server/src/quark_vod/engine/drives/providers/` 下的 `quark_drive.py`
- `apps/server/src/quark_vod/engine/transfer/` 下的 `transfer.py`
- `apps/server/src/quark_vod/infrastructure/cache/` 下的 `media_cache.py`
- `apps/server/src/quark_vod/infrastructure/config/` 下的 `config.py`
- `apps/server/src/quark_vod/infrastructure/http/` 下的 `download_http.py`
- `apps/server/src/quark_vod/integrations/hometheater/` 下的 `vod_automation.py`
- `apps/server/src/quark_vod/integrations/openlist/` 下的 `openlist_client.py`
- `apps/server/src/quark_vod/workers/maintenance/` 下的 `selfheal.py`
- `apps/server/tests/host_integration_cases/` 下的 `test_daily_prune_and_populate.py`
- `apps/server/tests/` 下的 `test_admin_reset_intent.py`、`test_admin_session_revocable.py`、`test_alipan_drive.py`、`test_automation.py`、`test_cinema_collections.py`、`test_cleaner_security.py`、`test_continuous_round1_track_b.py`、`test_continuous_round2.py`、`test_continuous_round3.py`、`test_continuous_round4.py`、`test_download_http.py`、`test_drive_admin_api.py`、`test_drive_hotplug.py`、`test_drive_hotplug_playback.py`、`test_drive_review_entries.py`、`test_drive_review_state.py`、`test_integrity_repairs.py`、`test_jellyfin_delivery.py`、`test_media_cache.py`、`test_multi_drive_service.py`、`test_native_drive_lifecycle.py`、`test_notification_settings.py`、`test_operational_events.py`、`test_playback_coordinator.py`、`test_playback_decode.py`、`test_playback_jobs.py`、`test_post_fix_audit_fixes.py`、`test_prefetch_and_subtitle_safety.py`、`test_prefetch_session_dto.py`、`test_public_api.py`、`test_remaining_audit_fixes.py`、`test_runtime_settings.py`、`test_search_ai.py`、`test_search_recall_ticket_b.py`、`test_search_status.py`、`test_season_consistency_and_populate.py`、`test_server_logging.py`、`test_share_profile_and_recursion.py`、`test_source_engine.py`、`test_source_match_and_search_audit_fixes.py`、`test_source_replacement.py`、`test_source_selection_consistency.py`、`test_spider_registry.py`、`test_stage2_diagnostics.py`、`test_standalone_playback.py`、`test_state_governance.py`、`test_stream_and_state.py`、`test_transfer_evolution.py`、`test_transfer_recovery.py`、`test_upgrade_compat.py`、`test_vod_workflows.py`、`test_webui_v2.py`、`test_workbench_host_results.py`、`test_workbench_preferences.py`
- `docs/` 下的 `architecture-round-1.md`、`architecture-round-2.md`、`architecture.md`、`automation.md`、`current-audit-20261212.md`、`deep-audit.md`、`multi-drive.md`、`post-fix-audit-20261212.md`、`refactor-4.0.md`、`source-matching-design.md`、`unified-cinema.md`
- `docs/audit_repros/` 下的 `automation_integrity_20261213.py`、`current_audit_20261212.py`、`post_fix_audit_20261212.py`
- `tests/contracts/` 下的 `test_client_api.py`
- `tests/e2e/` 下的 `verify_cinema_collections_ui.py`、`verify_cinema_interactions_ui.py`、`verify_cinema_wiring.py`、`verify_first_run_ui.py`、`verify_unified_live.py`、`verify_workbench_live.py`
- `tests/integration/` 下的 `test_version_consistency.py`、`test_web_media_proxy.py`、`verify_installed.py`

## 验收结果

| 入口 | 文件数 | unittest 通过 | 条件跳过 |
| --- | ---: | ---: | ---: |
| 服务端 | 122 | 1,962 | 13 |
| 集成 | 11 | 182 | 3 |
| 客户端契约 | 1 | 8 | 0 |
| 合计 | 134 | 2,152 | 16 |

134 个独立进程退出码均为 0。名称解析另有 39 项独立检查。未挂载宿主同步脚本与 Hub 源码，`test_search_status.py` 原条件跳过 13 项，`test_web_media_proxy.py` 原条件跳过 3 项。真实 FastAPI 响应到 SDK 的契约测试已启用。架构守护 5 项、生命周期 29 项及选源过程中切换配置的 2 项均已计入服务端总数。

- Node 22 的 SDK 23 项和管理台 319 项通过。SDK、Player、UI、管理台类型检查及管理台格式、构建、只读检查通过。HTML 与 10 个内容寻址资源和工作树一致。
- wheel 与 sdist 分别非 editable 安装。每种安装和第三个非 root、只读根、无网络容器都通过 19 项安装检查以及 10 项账本、13 项私密状态和 29 项播放生命周期测试。三个审计复现脚本退出码为 0，其中后修复审计报告 19 项回归通过。慢刷新模拟器忽略超时，20 ms 预算下仍耗时约 150 ms，未签发可读结果。线程等待不能抢占任意阻塞的插件。
- 影院 API 接线 5 项通过，外部请求和媒体写入均为 0。无网络 Chromium 验证首次配置与保存的 6 个宽度、2 个主题、4 种视图，独立 API 与 worker 的安装版工作台，统一管理台，以及 2,204 部合成作品的订阅、取消、季集、日历与片库。首次工作台运行找不到默认浏览器路径，改为镜像内置 Chromium 后复跑通过。
- 仅在登记的临时目录内构建、运行及回收。未运行依赖 Hub 的影院交互脚本、生产部署、全家桶重建、外部账号、真实网盘保存或物理终端实播。未修改 Rust，未运行 Cargo。未提交或推送。

## 复验命令

下列命令在仓库根执行。T 为本次独立登记的临时目录，可替换为新的任务目录。构建依赖与浏览器驱动先下载到任务目录，安装和容器验收只用本地文件。脚本在隔离副本内运行，避免测试寻找相邻的真实宿主项目。

```bash
set -eu
export T P=/tmp/ai-work/quark-vod-arch-8h/venv/bin/python
export TMPDIR="$T/tmp"
mkdir -p "$T"/{tmp,bin,home,work,wheels}
chmod 700 "$T/tmp"
rsync -a --delete --exclude='__pycache__' --exclude='.pytest_cache' --exclude='*.egg-info' \
  --exclude='/apps/server/build/' --exclude='var/' apps contracts core deploy examples packages \
  tests tools node_modules docs .github .dockerignore .env.example .gitignore *.md \
  LICENSE NOTICE Makefile *.json "$T/work/"
docker run --pull never --network none --read-only --rm --user "$(id -u):$(id -g)" \
  node:22-bookworm-slim cat /usr/local/bin/node > "$T/bin/node"
chmod 700 "$T/bin/node"
python3 /tmp/ai-work/quark-vod-arch-8h/arch_metrics.py
git diff --check -- apps tests docs tools '*.md'
(
  cd "$T/work"
  printf '%s\n' apps/server/tests/test_*.py tests/integration/test_*.py tests/contracts/test_*.py |
    xargs -P 3 -n 1 bash -ec '
      scratch=$(mktemp -d "$T/tmp/check.XXXXXX")
      mkdir "$scratch/home"
      env -i LANG=C.UTF-8 TZ=Asia/Shanghai PATH="$T/bin:/usr/local/bin:/usr/bin:/bin" \
        HOME="$scratch/home" TMPDIR="$scratch" VOD_BASE_DIR="$scratch/runtime" \
        VOD_TEST_CLIENT_SDK=1 "$P" -BI "$1"
    ' check
  env -i LANG=C.UTF-8 PATH="$T/bin:/usr/local/bin:/usr/bin:/bin" HOME="$T/home" \
    TMPDIR="$T/tmp" VOD_BASE_DIR="$T/tmp/wiring" "$P" -BI tests/e2e/verify_cinema_wiring.py
)
cp -a "$T/work" "$T/node-work"
docker run --pull never --rm --network none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -v "$T/node-work:/work" -w /work node:22-bookworm-slim sh -ec '
  npm run typecheck -w @quark-vod/sdk -w @quark-vod/player -w @quark-vod/ui
  npm test -w @quark-vod/sdk
  npm run typecheck -w @quark-vod/admin
  npm test -w @quark-vod/admin
  npm run lint-format -w @quark-vod/admin
  npm run build -w @quark-vod/admin
  npm run check -w @quark-vod/admin
'
diff -qr "$T/node-work/apps/server/src/quark_vod/static" "$T/work/apps/server/src/quark_vod/static"

export HOME="$T/home" PIP_CONFIG_FILE=/dev/null PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
"$P" -BI -c 'import importlib.metadata as m; print("\n".join(f"{d.name}=={d.version}" for d in m.distributions() if d.name!="pip"))' > "$T/requirements.txt"
"$P" -BI -m pip download --no-input --only-binary=:all: --retries 1 --timeout 8 \
  -d "$T/wheels" -r "$T/requirements.txt" 'build>=1.2,<2' 'setuptools>=77' wheel ruff
"$P" -BI -m pip download --no-input --only-binary=:all: --retries 1 --timeout 10 \
  -d "$T/wheels" playwright==1.65.3
export PIP_NO_INDEX=1 PIP_FIND_LINKS="$T/wheels"
python3 -m venv --without-pip "$T/pkg"
"$P" -BI -m pip --python "$T/pkg/bin/python" install -q build wheel setuptools ruff
"$T/pkg/bin/ruff" check --no-cache --select F821,F823 --output-format concise \
  apps/server/src apps/server/tests tests docs/audit_repros

cd "$T"
export HOME="$T/home" TMPDIR="$T/tmp" PIP_NO_INDEX=1 PIP_FIND_LINKS="$T/wheels" PIP_CONFIG_FILE=/dev/null
export PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
mkdir -p "$T/packwork" "$T/dist"
rsync -a --delete --exclude='__pycache__' "$T/work/apps/server/" "$T/packwork/"
"$T/pkg/bin/python" -BI -m build --no-isolation --outdir "$T/dist" packwork > "$T/build.log" 2>&1
for kind in whl tar.gz; do
  envdir="$T/installed-$kind"
  python3 -m venv --without-pip "$envdir"
  "$P" -BI -m pip --python "$envdir/bin/python" install --force-reinstall "$T"/dist/*."$kind" > "$T/install-$kind.log" 2>&1
  for test in tests/integration/verify_installed.py apps/server/tests/test_transfer_ledger.py apps/server/tests/test_private_state.py apps/server/tests/test_playback_lifecycle.py; do
    env -i PATH="$envdir/bin:/usr/local/bin:/usr/bin:/bin" LANG=C.UTF-8 \
      HOME="$T/home" TMPDIR="$T/tmp" VOD_BASE_DIR="$T/tmp/smoke-$kind" QV_TEST_INSTALLED=1 \
      "$envdir/bin/python" -BI "$T/work/$test" > "$T/$kind-$(basename "$test").log" 2>&1
    echo "$kind $test passed"
  done
done

docker run --rm --pull never --network none --read-only --user 10001:10001 \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit=128 --memory=256m --cpus=1 \
  --tmpfs /tmp:rw,exec,nosuid,nodev,size=160m -e HOME=/tmp -e VOD_BASE_DIR=/tmp/check \
  -e QV_TEST_INSTALLED=1 -v "$T/wheels:/wheels:ro" -v "$T/dist:/dist:ro" \
  -v "$T/work/tests/integration/verify_installed.py:/verify.py:ro" \
  -v "$T/work/apps/server/tests/test_transfer_ledger.py:/ledger.py:ro" \
  -v "$T/work/apps/server/tests/test_private_state.py:/private.py:ro" \
  -v "$T/work/apps/server/tests/test_playback_lifecycle.py:/playback.py:ro" \
  -w /tmp python:3.12-slim sh -ec '
    python -m venv --without-pip /tmp/checkenv
    python -m pip --python /tmp/checkenv/bin/python install -q --no-cache-dir \
      --no-compile --no-index --find-links /wheels /dist/*.whl
    /tmp/checkenv/bin/python -BI /ledger.py
    /tmp/checkenv/bin/python -BI /private.py
    /tmp/checkenv/bin/python -BI /playback.py
    /tmp/checkenv/bin/python -BI /verify.py
  ' > "$T/container.log" 2>&1
echo "container verified"

cd "$T/work"
for name in automation_integrity_20261213 current_audit_20261212 post_fix_audit_20261212; do
  scratch=$(mktemp -d "$T/tmp/audit.XXXXXX")
  env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 HOME="$scratch" TMPDIR="$scratch" VOD_BASE_DIR="$scratch/state" \
    "$T/installed-whl/bin/python" -BI "docs/audit_repros/$name.py" --work-dir "$T" > "$T/$name.log" 2>&1
  echo "$name completed"
done

set -- first_run_ui workbench_live unified_live cinema_collections_ui
docker run --pull never --rm --network none --read-only --user 10001:10001 \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit=512 --memory=2g --cpus=2 \
  --tmpfs /tmp:rw,exec,nosuid,nodev,size=750m -e HOME=/tmp -e VOD_BASE_DIR=/tmp/base \
  -e VOD_UI_EVIDENCE=/tmp/screens -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$T/wheels:/wheels:ro" -v "$T/dist:/dist:ro" -v "$T/work:/work:ro" \
  -w /work mcr.microsoft.com/playwright/python:v1.65.3-noble sh -ec '
    python -m venv --without-pip /tmp/e2e
    python -m pip --python /tmp/e2e/bin/python install -q --no-cache-dir \
      --no-compile --no-index --find-links /wheels /dist/*.whl playwright
    export PATH=/tmp/e2e/bin:$PATH
    export VOD_BROWSER_EXECUTABLE="$(find /ms-playwright -type f -name chrome -print -quit)"
    test -x "$VOD_BROWSER_EXECUTABLE"
    mkdir -p "$VOD_UI_EVIDENCE"
    ok=0
    for name in "$@"; do
      echo "BEGIN $name"
      case "$name" in
        workbench_live) options="--runtime-python /tmp/e2e/bin/python" ;;
        *) options="" ;;
      esac
      if PYTHONPATH=/work/apps/server/tests python -B "tests/e2e/verify_$name.py" $options; then
        echo "OK $name"
      else
        echo "FAILED $name"
        ok=1
      fi
    done
    exit "$ok"
  ' run "$@"
```
