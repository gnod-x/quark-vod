# Round 2 私密状态与恢复证据

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

2026-12-28，开发工作树离线验收。基线为 [Round 1 独立复审后的工作树](architecture-round-1.md)，未提交或部署。本轮生产源码的相对路径从 [quark_vod](../../../apps/server/src/quark_vod/) 开始。

## 诊断与选择

最紧急的风险是**读取旧状态也可能取得远端写入资格**。Round 1 的账本统一了主库写入，但多个副作用仍由独立文件授权。检查路径、读取、等待锁、写回和判断提交结果分属不同模块，进程间交错时它们可能对同一操作作出相反决定。

| 严重度 | 入口证据，行号指本轮修改前 | 可观察后果 |
| --- | --- | --- |
| 极高 | `application/playback/subtitles.py` 第 219 行读状态，第 223 行拿锁，第 236 行把旧状态连同退避时间写回 | 另一写者已提交且丢失响应，旧的 queued 覆盖 submitting。合成回归在旧代码上实际观测到 1 次多余提交 |
| 高 | `workers/scheduler/automation_runner.py` 第 249–253 行，发布队列抛错后直接移除参数 | 原子替换已生效、目录同步失败时，队列里可能留下无参数任务 |
| 高 | `application/library/workbench_media.py` 第 160、227 行的锁序相反。第 65 行替换后没有目录同步。工作台预检第 166 行只凭文件名后缀、时间和非符号链接决定删除 | 核实和执行可能相互阻塞。重启后可能缺少远端写入证据。无关 JSON 可能被清掉 |
| 高 | `infrastructure/config/runtime_settings.py` 第 150–158 行把目录拒绝打开和缺失混为一类。第 536、545、684、786–798 行直接依赖 TMDB、搜索、播放和驱动。自动化设置第 15 行把通知设置当作文件库 | 安全决定依赖读取入口。改变一个业务投影会影响其他功能的基础依赖 |
| 高 | `infrastructure/database/transfer_ledger.py` 新建候选与后续变更都直接使用秒级墙钟。恢复按 `updated_at DESC, id DESC` 判断当前行 | 模拟回拨 60 秒后能稳定复现第一次提交未知、第二次恢复报冲突。一次全量测试中也出现过同一冲突，但无法确认当时发生了时钟回拨 |

## 最终实现

[文件契约](../../architecture/storage.md#私密文件与故障恢复)定义通用 I/O 和业务决策之间的边界。保留 SQLite schema 4、drive-runtime schema 2、工作锁命名、独立 CAS 修订和现有外部接口。

- [private.py](../../../apps/server/src/quark_vod/infrastructure/storage/private.py)区分缺失与读取失败，校验目录、文件、锁和读写预算。独占创建不覆盖已有名字，替换和移除后同步目录。同步异常按提交结果未知处理。
- [runtime_document.py](../../../apps/server/src/quark_vod/infrastructure/config/runtime_document.py)校验设置，[runtime_settings.py](../../../apps/server/src/quark_vod/infrastructure/config/runtime_settings.py)负责提交，[connections.py](../../../apps/server/src/quark_vod/application/connections.py)负责公开字段、显式检查和客户端重置。移除通过模块表回写 STRM 前缀、冗余凭据缓存、通知设置充当文件库的路径和旧网盘配置模块。
- [drive_settings.py](../../../apps/server/src/quark_vod/engine/drives/drive_settings.py)为每次账号读取、编辑和搜索范围计算固定一份提供方目录。[drive_accounts.py](../../../apps/server/src/quark_vod/infrastructure/config/drive_accounts.py)只接收目录并处理私密账号文档。搜索范围从同一份文档提取非密钥字段，实际操作仍重验账号、对象与代次。
- [字幕恢复](../../../apps/server/src/quark_vod/application/playback/subtitles.py#L232)只枚举标识，锁内读取并逐次比较日志。写入 submitting 后才提交。换源和隔离恢复在作品锁内使用[同一日志](../../../apps/server/src/quark_vod/engine/transfer/replacement_journal.py)，核验 SQLite 发布收据后才能清理旧源。[账本](../../../apps/server/src/quark_vod/infrastructure/database/transfer_ledger.py#L72)保持候选排序不倒退，保存开始时间和过期判断继续用实际时钟。
- [任务入队](../../../apps/server/src/quark_vod/workers/scheduler/automation_runner.py#L252)在原锁内核对未知提交。[跳过规则](../../../apps/server/src/quark_vod/application/library/skip_journal.py)先记录意图，再由执行器联络插件。核实与执行按同一顺序拿锁，发布后丢失回复可以只整理意图。[预检整理](../../../apps/server/src/quark_vod/application/library/workbench_operations.py#L177)校验目录项、文档、过期和文件身份。
- [架构守护](../../../apps/server/tests/test_private_architecture.py)覆盖模块依赖、函数内导入、受管文件操作、旧入口和 API 直接访问私密快照。[故障测试](../../../apps/server/tests/test_private_state.py)覆盖跨进程锁、路径与文件替换、异常 JSON、限额、迟到错误和凭据隔离。静态分析无法证明任意反射调用、运行时行为和断电后的存储设备保证。

## 文件变更

与本轮开始前的工作树逐文件比较，新增 13、修改 102、删除 1，共 116 个文件。包含 63 个服务源码文件、38 个测试或验收脚本、1 个审计脚本和 14 份文档。新增 32 个服务器测试方法，原有 1,868 个方法名均保留。工作台子类继承运行了部分新增方法，因此新增通过项共 36 个。

<details>
<summary>按目录查看变更清单</summary>

**仓库根目录**

- 修改 `CLAUDE.md`、`README.md`、`SECURITY.md`

**`apps/server/src/quark_vod/api/admin`**

- 修改 `automation_api.py`、`operations_api.py`、`settings_api.py`、`transfer_admin_api.py`、`workbench_api.py`

**`apps/server/src/quark_vod/api/media`**

- 修改 `media_api.py`

**`apps/server/src/quark_vod/api/middleware`**

- 修改 `session_api.py`

**`apps/server/src/quark_vod/application/automation`**

- 修改 `automation_events.py`、`notifier.py`、`season_preferences.py`

**`apps/server/src/quark_vod/application/cinema`**

- 修改 `receipts.py`

**`apps/server/src/quark_vod/application`**

- 新增 `connections.py`

**`apps/server/src/quark_vod/application/devices`**

- 修改 `quark_accounts.py`

**`apps/server/src/quark_vod/application/library`**

- 新增 `skip_journal.py`
- 修改 `workbench_features.py`、`workbench_legacy.py`、`workbench_media.py`、`workbench_operations.py`、`workbench_settings.py`

**`apps/server/src/quark_vod/application/playback`**

- 修改 `subtitles.py`

**`apps/server/src/quark_vod/engine/drives`**

- 新增 `drive_settings.py`
- 修改 `drive_common.py`、`drive_owners.py`、`drive_plugins.py`、`drives.py`

**`apps/server/src/quark_vod/engine/drives/providers`**

- 修改 `alipan_drive.py`

**`apps/server/src/quark_vod/engine/matching`**

- 修改 `selection_snapshot.py`、`source_bindings.py`、`source_selection.py`

**`apps/server/src/quark_vod/engine/quality`**

- 修改 `share_profile.py`

**`apps/server/src/quark_vod/engine/search`**

- 修改 `panshare_matrix.py`

**`apps/server/src/quark_vod/engine/transfer`**

- 新增 `replacement_journal.py`
- 修改 `replacement.py`、`transfer.py`、`transfer_audit.py`、`transfer_confirmation.py`、`transfer_recovery.py`

**`apps/server/src/quark_vod/infrastructure/cache`**

- 修改 `media_cache.py`

**`apps/server/src/quark_vod/infrastructure/config`**

- 新增 `drive_accounts.py`、`runtime_document.py`
- 修改 `automation_settings.py`、`config.py`、`notification_settings.py`、`runtime_settings.py`
- 删除 `drive_settings.py`

**`apps/server/src/quark_vod/infrastructure/database`**

- 修改 `db.py`、`storage_status.py`、`transfer_ledger.py`

**`apps/server/src/quark_vod/infrastructure/security`**

- 修改 `admin_auth.py`

**`apps/server/src/quark_vod/infrastructure/storage`**

- 新增 `__init__.py`、`job_store.py`、`private.py`、`subtitle_intents.py`

**`apps/server/src/quark_vod/integrations/hometheater`**

- 修改 `daily_update_and_prune.py`、`episode_artwork.py`、`vod_automation.py`

**`apps/server/src/quark_vod/integrations/strm`**

- 修改 `strm_manager.py`

**`apps/server/src/quark_vod/workers/maintenance`**

- 修改 `drive_runtime_maintenance.py`、`quark_owner_backfill.py`、`selfheal.py`

**`apps/server/src/quark_vod/workers/scheduler`**

- 修改 `automation_child.py`、`automation_runner.py`、`workbench_child.py`

**`apps/server/tests`**

- 新增 `test_private_architecture.py`、`test_private_state.py`
- 修改 `test_admin_session_revocable.py`、`test_alipan_drive.py`、`test_automation.py`、`test_automation_workbench.py`、`test_continuous_round1_track_a.py`、`test_continuous_round3.py`、`test_daily_resume.py`、`test_drive_admin_api.py`、`test_drive_hotplug.py`、`test_drive_hotplug_automation.py`、`test_drive_hotplug_canary.py`、`test_drive_hotplug_playback.py`、`test_drive_review_entries.py`、`test_drive_runtime_maintenance.py`、`test_drive_settings.py`、`test_multi_drive_service.py`、`test_native_drive_lifecycle.py`、`test_p115_drive.py`、`test_portable_config.py`、`test_post_fix_audit_fixes.py`、`test_prefetch_and_subtitle_safety.py`、`test_remaining_audit_fixes.py`、`test_runtime_settings.py`、`test_search_ai.py`、`test_search_evolution.py`、`test_season_consistency_and_populate.py`、`test_source_replacement.py`、`test_source_selection_consistency.py`、`test_stream_and_state.py`、`test_transfer_evolution.py`、`test_transfer_recovery.py`、`test_workbench.py`、`test_workbench_legacy.py`、`test_workbench_media.py`

**`docs`**

- 新增 `architecture-round-2.md`
- 修改 `architecture.md`、`automation.md`、`multi-drive.md`、`notification-settings.md`、`quickstart.md`、`refactor-4.0.md`、`transfer-evolution.md`、`transfer-recovery.md`、`unified-migration.md`、`workbench-operations.md`

**`docs/audit_repros`**

- 修改 `post_fix_audit_20261212.py`

**`tests/integration`**

- 修改 `test_search_recall_phase1.py`、`verify_installed.py`

</details>

## 度量

以 `python3 /tmp/ai-work/quark-vod-arch-8h/arch_metrics.py` 同口径复测。外部 history.md 的 49,409 行与 512 处函数内导入是较早记录。本轮动手前的直接测量、保留的初始源码快照复算和仓内 Round 1 记录均为 49,423 行、510 处。逆向边按脚本指定层对计数，另外三类跨层引用单列。强连通分量构成从脚本已有的模块邻接表与分量集合另行统计。

| 指标 | Round 1 | Round 2 |
| --- | ---: | ---: |
| 生产源码中 `db._conn(` 文本出现次数 | 49 | 47 |
| Python 文件 / 行 | 183 / 49,423 | 192 / 49,805 |
| 超过 500 / 800 行 | 31 / 14 | 28 / 13 |
| 函数内导入 / global 语句 | 510 / 33 | 475 / 30 |
| 逆向边总数 | 141 | 121 |
| 基础设施到应用 / 引擎 / 集成 / worker | 9 / 20 / 3 / 4 | 3 / 9 / 0 / 4 |
| 引擎到基础设施 / API 到引擎 / API 到基础设施 | 109 / 39 / 52 | 111 / 44 / 56 |
| 成环模块总数 | 89 | 75 |
| 各有环强连通分量的模块数 | 87 + 2 | 73 + 2 |
| 顶层导入环 / Python 语法错误 | 0 / 0 | 0 / 0 |
| 管理台 / SDK 行数 | 12,634 / 390 | 12,634 / 390 |

配置和私密存储两个包已全部退出环。成环模块仍分布在应用、引擎、基础设施、集成、CLI 和 worker。新增直接跨层导入以及增加的 382 行生产 Python 已计入。按 Python AST 统计，直接调用 `os.replace` 的位置从 27 处降至 16 处，文件同步集中在通用操作中。此统计不包括方法调用形式的替换，也不表示所有剩余文件均属私密文档。

## 离线验证

| 入口 | 文件数 | unittest 通过 | 条件跳过 |
| --- | ---: | ---: | ---: |
| apps/server/tests | 120 | 1,922 | 13 |
| tests/integration | 11 | 182 | 3 |
| tests/contracts | 1 | 8 | 0 |
| 合计 | 132 | 2,112 | 16 |

132 个进程退出码均为 0。名称解析的 39 个独立检查另计。未挂载宿主同步脚本和 Hub 源码，触发 `test_search_status.py` 的 13 项与 `test_web_media_proxy.py` 的 3 项原有跳过条件。真实 FastAPI 响应交给 SDK 消费的测试已启用。SDK 23 项、管理台 319 项通过，类型检查、格式、构建与资源检查通过，10 项静态资源和 HTML 与工作树一致。最初复制依赖时漏了依赖包自己的 build 子目录，修正临时副本后重跑全部前端门禁。

wheel、sdist 安装和非 root 受限容器分别通过 19 项安装检查、10 项账本测试和 12 项私密状态测试。三个审计复现脚本均正常退出。前两个提供离线观测，最后一个通过 19 个回归断言。未接入真实账号、宿主工程、生产容器、线上媒体或运行数据。没有本地 Rust 工具链，未改动或验证 Rust。没有用离线结果替代真实设备、浏览器或线上验收。

### 独立审查后的异常边界补验

上表记录补验前的全量结果。审查后统一了[换源日志的错误映射](../../domains/transfer-recovery.md#私密日志与时钟回拨)，并修复临时文件清理掩盖首次发布错误的问题。新增 4 个测试方法，覆盖权限异常、损坏记录、隔离恢复预留回滚、发布后整理失败和双重 I/O 故障。修复后用给定 venv 的 `python -BI` 逐文件复跑 `test_private_state.py`、`test_private_architecture.py`、`test_source_replacement.py`、`test_transfer_recovery.py`、`test_transfer_ledger.py`，共 90 项通过。另跑 `test_transfer_architecture.py`，4 项通过。静态度量复测为 49,816 行，逆向边仍为 121，成环模块仍为 75。

### 复验命令

下列命令使用独立登记的空任务目录 `$T`，从开发仓根目录执行。每文件独立 Python 进程，三个并发，省略逐文件日志重定向。包构建部分使用已在该任务目录准备的离线 wheels 和独立 build 环境，运行时依赖版本取自给定测试 venv。

```bash
set -eu
export T P=/tmp/ai-work/quark-vod-arch-8h/venv/bin/python
export TMPDIR="$T/tmp"
mkdir -p "$T"/{tmp,bin,home,work}
chmod 700 "$T/tmp"
rsync -a --exclude='__pycache__' --exclude='.pytest_cache' --exclude='*.egg-info' \
  --exclude='/apps/server/build/' --exclude='var/' apps contracts core deploy examples packages \
  tests tools node_modules docs .github .dockerignore .env.example .gitignore *.md \
  LICENSE NOTICE Makefile *.json "$T/work/"
docker run --pull never --rm --network none --user "$(id -u):$(id -g)" \
  --read-only node:22-bookworm-slim cat /usr/local/bin/node > "$T/bin/node"
chmod 700 "$T/bin/node"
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
)
python3 /tmp/ai-work/quark-vod-arch-8h/arch_metrics.py
git diff --check -- apps tests docs tools CLAUDE.md README.md SECURITY.md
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
  for test in tests/integration/verify_installed.py apps/server/tests/test_transfer_ledger.py apps/server/tests/test_private_state.py; do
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
  -w /tmp python:3.12-slim sh -ec '
    python -m venv --without-pip /tmp/checkenv
    python -m pip --python /tmp/checkenv/bin/python install -q --no-cache-dir \
      --no-compile --no-index --find-links /wheels /dist/*.whl
    /tmp/checkenv/bin/python -BI /ledger.py
    /tmp/checkenv/bin/python -BI /private.py
    /tmp/checkenv/bin/python -BI /verify.py
  '

cd "$T/work"
for name in automation_integrity_20261213 current_audit_20261212 post_fix_audit_20261212; do
  scratch=$(mktemp -d "$T/tmp/audit.XXXXXX")
  env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 HOME="$scratch" TMPDIR="$scratch" \
    "$T/installed-whl/bin/python" -BI "docs/audit_repros/$name.py" --work-dir "$T" > "$T/$name.log" 2>&1
  echo "$name completed"
done
```

## 余留风险

1. [配置应用](../../../apps/server/src/quark_vod/infrastructure/config/config.py#L433)仍逐项赋值，[播放客户端和任务，原 server.py 第 38 行](architecture-round-3.md#旧入口对照)仍有进程级所有者。写者串行无法保证读者在一个请求内取得同一代配置。下一轮优先把不可变运行快照、客户端和执行器生命周期收归 API、worker、CLI 的组合根。
2. [数据库查询](../../../apps/server/src/quark_vod/infrastructure/database/db.py#L1121)仍导入应用调度，[转存服务](../../../apps/server/src/quark_vod/engine/transfer/transfer.py#L697)直接调度字幕并依赖清理。另一个二节点环在 `skip_manager.py` 和 `sync_aniskip.py`。优先按用例拆开运行控制、领域判断和外部 I/O，保留完整的身份、文件、归属和发布门禁。
3. [设备契约](../../../contracts/v1/engine.ts#L85)含播放准备和按操作 ID 恢复。[设备路由](../../../apps/server/src/quark_vod/api/client/client_api.py#L80)只公开能力和已保存片库。[管理台](../../../apps/admin/src/pages/cinema/useCinema.ts#L676)仍自己提交和轮询。要扩展设备播放，需先明确设备授权、服务端幂等收据和契约测试。现有只读令牌不能获得管理写权限。
