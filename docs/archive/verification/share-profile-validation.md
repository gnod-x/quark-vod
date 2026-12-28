# 分享画像阶段验收

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

## Stage 2：后端审查修复与 WebUI V4

日期：2026-12-06。规格为任务目录中的 `stage2-spec.md`；仅验证本地源码、生成资源和合成接口，不代表生产部署、真实云转存、解码或设备播放验收。下方 Stage 1 是历史记录，其中发行与统一保留服务的操作均未在 Stage 2 重做。

### 最终实现

- 后端统一 `public_summary` 白名单与干净的顶层文件树，保留内部精确文件身份；修复原始直搜截断缓存复用、无 S01 单季范围、合集祖先判断、季目录备注和发布组前缀。主库 `db.py` 未修改，schema 保持 3。
- WebUI 按 token 保留画像，明确能力标记后后台预检前 5 条，支持继续 5 条、匹配筛选和画质排序。批次不占同步操作门禁，切范围中止，旧批次不覆盖较新的手动检查。
- `#cinemaFiles` 增加全包/本季画质与季覆盖汇总、匹配列表路径/时长及只读全包树；网盘直搜通过 `#cinemaRawFiles` 检查并回填画像。保留稳定 ID、精确文案、CSP、键盘与焦点协议。
- 实现与协议见[分享画像](../../domains/share-profile.md)、[统一影院](../../domains/unified-cinema.md)及[前端说明](../../../apps/admin/README.md)。

### 全部门禁实测

| 门禁 | 最终结果 |
| --- | --- |
| 隔离 `node:22-bookworm-slim` 的 `npm ci` | 通过；依赖及 npm 缓存只写任务目录 |
| `npm run typecheck` | 通过，TypeScript strict |
| `npm test` | 7 个文件、139/139 项通过；影院 92 项，原 40 项画质断言保留 |
| `npm run lint-format` | 通过，多行源码、空白与换行检查正常 |
| `npm run build` | 通过，10 个 SHA-256 资源：9 JS + 1 CSS |
| `npm run check` | 通过，生成 HTML/manifest/资源逐字节一致 |
| 全量后端离线回归 | 73 个脚本最终通过；1004/1004 项 unittest，0 跳过；另有名称解析 39 项 PASS 与 wiring 5 项检查 |
| 重点后端门禁 | `test_web_build` 3、`test_admin_assets` 7、`test_webui_contract` 3、`test_webui_v2` 10、`test_cinema_api` 8、`test_share_profile_and_recursion` 50、`test_search_quality` 43，全部通过 |
| 生产资源浏览器回归 | 48/48 状态通过：1440/1024/820/768/390/320px × 浅深主题 × 候选/匹配/文件树/直搜弹窗 |
| 浏览器边界 | 页面和弹窗无横向溢出，桌面 36px/触屏 44px，零内联资源、持久凭据、控制台/页面/HTTP 错误；只读树、Escape 与焦点返回正常 |
| 源码与文档核对 | Python AST、相对引用、`git diff --check`、类型与内联资源边界通过；schema 3，仓库无 `node_modules` |

后端使用指定解释器 `/home/dong/releases/quark-vod/3.7.0-search-spider-opt-20261206/venv/bin/python -B`，`PYTHONPATH` 首项为本仓库 `app`，按逐文件隔离进程执行全部 `tests/test_*.py`（仅排除 `test_portal_vod.py`、`test_probe_wrapper.py`），并执行 `verify_cinema_wiring.py`。现役解释器缺少可选 cryptography 测试依赖，仅在任务目录只读链接本机既有包并追加至测试 `PYTHONPATH`；未安装或改写现役 venv。

全量执行原始记录为 72 个脚本通过、`test_web_build.py` 因临时 Node 桥接环境失败。修复临时依赖目录名称和 Vite 临时目录写权限后，只定向复测该文件，3/3 通过且没有跳过。桥接实际在 Node 22 容器运行原有 `--check`，仓库只读、任务内依赖可写，断言生成资源前后字节不变。最终汇总按该复测替换失败脚本结果，不重复累计测试数；原始失败日志保留。

前端门禁使用当前 UID/GID、1.5 GiB 内存与 2 CPU 的 Node 22 容器；`node_modules` 和 npm 缓存挂载自任务目录。浏览器回归脚本为 [verify_share_profile_ui.py](../../../tests/e2e/verify_share_profile_ui.py)，复用本机既有 Playwright/Chromium 和只读运行库，通过任务内字体配置加载既有中文字体，没有向宿主安装依赖。

### 独立复核与收尾

AGY 已独立复核以下内容并确认通过：

- 后端关键回归套件（`test_share_profile_and_recursion`、`test_search_quality`、`test_cinema_api`、`test_admin_assets`、`test_webui_contract`、`test_webui_v2`、`verify_cinema_wiring`）全部通过。
- 对真实《单身即地狱》多条夸克分享执行只读复核（使用隔离临时 `VOD_DATA_DIR`，零云写、零主库改动）：验证 `S05（4点后上传）/01.mp4`、`1-2季/第一季/Singles.Inferno...`、`16539-单身即地狱/S01/【tvzongheba】E01.mkv` 准确命中并识别 `1080P (1920×1080)·夸克信息`，根目录跨季裸数字零误报，压缩包与失效链准确识别；公开 `public_summary` 与 `tree` 无内部 `matched_files`、`season_structure` 或 `parent_fid` 泄漏。
- 人工审阅 1440px / 390px 浅深主题浏览器截图（`#cinemaFiles` 全部文件树与 `#cinemaRawFiles` 直搜查包内），确认中文排版、长路径换行、画质分布胶囊、圆角与留白正常，零横向溢出。
- 隔离任务目录、临时前端依赖、缓存与诊断日志已全部回收；仓库保持在 `dev` 分支，无 `node_modules`，未执行 `git commit/push`。

## Stage 1：历史后端离线验收

日期：2026-12-06（Asia/Shanghai）。仅代表本地源码和隔离验证，不代表生产部署或真实云转存/解码验收。

### 实施与保护

- 规格来源：用户提供的 `stage1-backend-spec.md`；实现说明见[分享画像与递归验源](../../domains/share-profile.md)。
- 主状态库 `db.py` 无修改，`SCHEMA_VERSION` 及隔离数据库 `PRAGMA user_version` 均为 3。
- 保留身份优先、精确 fid、保存意图、未知写入恢复、作品/维护锁和 Bearer 边界。
- 未修改前端源码或静态产物，未执行 git commit/push、发布或生产切换。

### 全量离线结果

- 按 `Makefile` 逐文件运行全部 `tests/test_*.py`，排除既有的 `test_portal_vod.py`、`test_probe_wrapper.py`，并加跑 `tests/e2e/verify_cinema_wiring.py`：**73/73 个脚本返回 0**。
- 按顶层脚本输出统计，unittest 登记 1000 项：999 项通过、1 项条件跳过；宿主子套件由其包装测试另外覆盖。
- `test_name_parser.py` 的独立脚本输出 39 项 PASS；影院 wiring 的 5 个业务检查通过。
- 新增 `test_share_profile_and_recursion.py`：46/46 项通过。
- 唯一条件跳过：`test_web_build.py::test_frontend_check_does_not_write`；本机没有 Node/Vite 源码构建依赖，按原有 `skipUnless(BUILD_READY)` 执行。其余静态 manifest/hash/引用闭包检查通过；没有把跳过计作执行通过。
- 本轮全量耗时 44.31 秒（3 个独立进程并发执行测试文件，各文件保持进程隔离）。

实际解释器及源码导入路径：

```text
/home/dong/releases/quark-vod/3.7.0-search-spider-opt-20261206/venv/bin/python
/home/dong/projects/quark-vod-workbench/app/quark_vod/__init__.py
```

所有源码测试使用 `-B`，未使用 `-I`。指定现役解释器缺少可选的 cryptography 测试依赖；本轮在任务临时目录只读链接本机已有 cryptography 和对应 `_cffi_backend`，仅把该目录追加至测试 `PYTHONPATH`，未向现役 venv 安装或改写依赖。测试数据、账号字符串及媒体身份均为合成 fixture，不访问真实 Quark/TMDB/AI 账号；本地回环 HTTP fixture 不属于外网请求。

复跑方式（`TEST_DEPS` 指向隔离的离线测试依赖目录；临时依赖和日志在收尾后回收）：

```sh
PY=/home/dong/releases/quark-vod/3.7.0-search-spider-opt-20261206/venv/bin/python
export PYTHONPATH=/home/dong/projects/quark-vod-workbench/app:"$TEST_DEPS"
export PYTHONDONTWRITEBYTECODE=1
"$PY" -B -c 'import quark_vod; print(quark_vod.__file__)'
for file in tests/test_*.py; do
  case "$file" in tests/test_portal_vod.py|tests/test_probe_wrapper.py) continue ;; esac
  "$PY" -B "$file" || exit 1
done
"$PY" -B tests/e2e/verify_cinema_wiring.py
```

### 逐文件结果

| 脚本 | unittest 项数 | 额外 PASS 断言 | 结果 |
| --- | ---: | ---: | --- |
| `test_admin_assets.py` | 7 | 0 | 通过 |
| `test_admin_reset_intent.py` | 11 | 0 | 通过 |
| `test_audit_portability_and_format_recovery.py` | 5 | 0 | 通过 |
| `test_audit_recovery_and_registration.py` | 9 | 0 | 通过 |
| `test_automation.py` | 25 | 0 | 通过 |
| `test_automation_workbench.py` | 14 | 0 | 通过 |
| `test_quark_storage.py` | 9 | 0 | 通过 |
| `test_cinema_api.py` | 8 | 0 | 通过 |
| `test_cinema_discovery_posters.py` | 6 | 0 | 通过 |
| `test_cleaner_security.py` | 4 | 0 | 通过 |
| `test_client_and_cache_lifecycle.py` | 11 | 0 | 通过 |
| `test_cupo_optimizations.py` | 42 | 0 | 通过 |
| `test_db_lifecycle.py` | 6 | 0 | 通过 |
| `test_download_http.py` | 5 | 0 | 通过 |
| `test_fongmi_provider.py` | 8 | 0 | 通过 |
| `test_host_integration.py` | 27 | 0 | 通过 |
| `test_integration_paths.py` | 2 | 0 | 通过 |
| `test_media_cache.py` | 9 | 0 | 通过 |
| `test_metadata_external_roots.py` | 12 | 0 | 通过 |
| `test_metadata_mapping.py` | 4 | 0 | 通过 |
| `test_name_parser.py` | 0 | 39 | 通过 |
| `test_notification_settings.py` | 18 | 0 | 通过 |
| `test_notifier_config.py` | 12 | 0 | 通过 |
| `test_operational_events.py` | 5 | 0 | 通过 |
| `test_playback_coordinator.py` | 25 | 0 | 通过 |
| `test_playback_decode.py` | 1 | 0 | 通过 |
| `test_portable_config.py` | 18 | 0 | 通过 |
| `test_prefetch_and_subtitle_safety.py` | 10 | 0 | 通过 |
| `test_prefetch_session_dto.py` | 14 | 0 | 通过 |
| `test_public_api.py` | 12 | 0 | 通过 |
| `test_quark_official.py` | 11 | 0 | 通过 |
| `test_quark_official_oauth.py` | 2 | 0 | 通过 |
| `test_repair_live_routes.py` | 2 | 0 | 通过 |
| `test_retired_jellyfin_defaults.py` | 10 | 0 | 通过 |
| `test_runtime_settings.py` | 7 | 0 | 通过 |
| `test_search_ai.py` | 7 | 0 | 通过 |
| `test_search_evolution.py` | 29 | 0 | 通过 |
| `test_search_plugins.py` | 21 | 0 | 通过 |
| `test_search_quality.py` | 43 | 0 | 通过 |
| `test_search_scheduling.py` | 15 | 0 | 通过 |
| `test_search_spiders.py` | 47 | 0 | 通过 |
| `test_search_status.py` | 7 | 0 | 通过 |
| `test_server_logging.py` | 1 | 0 | 通过 |
| `test_share_profile_and_recursion.py` | 46 | 0 | 通过 |
| `test_source_replacement.py` | 22 | 0 | 通过 |
| `test_spider_benchmark.py` | 13 | 0 | 通过 |
| `test_spider_canary.py` | 24 | 0 | 通过 |
| `test_spider_dsl.py` | 23 | 0 | 通过 |
| `test_spider_production_rules.py` | 13 | 0 | 通过 |
| `test_spider_public_transport.py` | 12 | 0 | 通过 |
| `test_spider_registry.py` | 9 | 0 | 通过 |
| `test_stage2_diagnostics.py` | 5 | 0 | 通过 |
| `test_standalone_playback.py` | 5 | 0 | 通过 |
| `test_stream_and_state.py` | 84 | 0 | 通过 |
| `test_sync_check.py` | 1 | 0 | 通过 |
| `test_transfer_evolution.py` | 21 | 0 | 通过 |
| `test_transfer_recovery.py` | 12 | 0 | 通过 |
| `test_unified_cli.py` | 3 | 0 | 通过 |
| `test_upgrade_compat.py` | 15 | 0 | 通过 |
| `test_version_consistency.py` | 5 | 0 | 通过 |
| `test_web_build.py` | 3 | 0 | 通过；1 项按条件跳过 |
| `test_webui_contract.py` | 3 | 0 | 通过 |
| `test_webui_v2.py` | 10 | 0 | 通过 |
| `test_workbench.py` | 14 | 0 | 通过 |
| `test_workbench_calendar.py` | 24 | 0 | 通过 |
| `test_workbench_features.py` | 3 | 0 | 通过 |
| `test_workbench_host_results.py` | 5 | 0 | 通过 |
| `test_workbench_legacy.py` | 28 | 0 | 通过 |
| `test_workbench_media.py` | 26 | 0 | 通过 |
| `test_workbench_metadata.py` | 8 | 0 | 通过 |
| `test_workbench_people_images.py` | 8 | 0 | 通过 |
| `test_workbench_preferences.py` | 14 | 0 | 通过 |
| `verify_cinema_wiring.py` | 0 | 0 | 通过 |

### 发行包与容器检查

- 在隔离源码副本中，使用本机既有 wheelhouse、`--no-index` 和 `build --no-isolation` 构建 wheel/sdist；仓库未产生 build/dist/egg-info 中间目录。
- wheel、sdist 分别安装到仓库外新建的 `venv --copies` 环境；没有 editable 安装。两个环境均运行 `tests/integration/verify_installed.py`，各通过 14 项检查，包括安装来源、CLI、HTTP、鉴权、共享状态、worker 演练和包内 wrapper。安装态检查依照仓库契约使用 `-BI`，与源码测试的导入方式区分。
- 受限容器以本地既有 3.7.0 镜像提供运行依赖，只读挂载本轮新 wheel 的独立安装目录并验证导入来源；`--pull never`、`--network none`、UID/GID 10001、只读根、256 MiB、128 PID、cap-drop ALL、no-new-privileges。12 项检查通过，包括新接口鉴权/边界、原生 4K、0600 缓存、无副作用读取及 schema 3。
- 没有构建或替换生产镜像、重启现役服务或挂载现役数据。
- `git diff --check` 通过；独立缓存、接口和回归代码均已归正式工作树。

构建产物校验值（临时 wheel/sdist 在验证后回收）：

| 产物 | SHA-256 |
| --- | --- |
| `quark_vod-3.7.0-py3-none-any.whl` | `a8b03d417f2642ce3c482d7b2abe18eb0f41c1669ebd0957c8d08645e8aff665` |
| `quark_vod-3.7.0.tar.gz` | `cf7d207779343c41390245137bea1582826f554c84eacbbd240927b49b4f2865` |

### 收尾与保留告警

- 统一保留服务已于 2026-12-06 完成 apply；本任务 `stage1-generated` 临时目录已回收，删除前占用 224194560 字节，包含构建副本、发行包、隔离安装、测试依赖与原始测试日志。最终实现及逐文件验收结果保存在本仓库。
- 本轮新增的 pip wheel 缓存经 SHA-256 和 origin URL 双重核对后定点移除；未清理其他 pip 缓存，未改写现役 venv。
- 用户原始 `stage1-backend-spec.md` 和 `stage1-codex-output.txt` 保留。统一报告发现的 `live-ro-data` 等未登记项原样保留，没有下钻或删除未知数据。
- 历史镜像 `quark-vod-a4-current-image` 因 `image_has_child_reference` 被安全跳过；既有恢复组身份变化、恢复版本超限及未登记项告警仍在，没有强制删除或修改生产回滚配置。固定结果见 `/home/dong/.local/state/ai-artifact-retention/latest.json`。
- 最后核对分支仍为 `dev`，共 17 个修改或新增文件；Python AST、文档相对链接及 `git diff --check` 通过。未执行 git commit/push。
