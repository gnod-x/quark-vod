# Quark-VOD 架构审计与离线验收 · Round 1

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

基线为 `c7b553106352`。本轮只重构服务端转存账本。现行规范见[系统架构](../../architecture/storage.md#转存账本)和[恢复流程](../../domains/transfer-recovery.md)，本文记录审计证据与复验方法。

## 风险排序

1. **转存写权限过宽，事务边界取决于调用方。** 基线 `db.upsert_transfer` 接受任意组合的状态字段，原行比较可选。换源在发布前重新读取并写 `found`，自愈在连接上下文内更新后再比较行数。部分命中时返回 `False` 仍可正常退出并提交，连带退役已命中行的队列。风险跨越保存、恢复、换源和媒体生命周期。本轮先处理这条链。
2. **SQLite 和本地文件、云操作之间存在中断点。** 提交响应丢失、发布前后进程退出和目录身份变化需要不同的恢复证据。原有换源路径会先提交候选再写日志，切换到其他文件的分支还可能在核对收据前整理日志。本轮把候选预留和日志写入放在一个 SQLite 写事务的生命周期内，先验收据再决定是否重入。文件系统和网盘仍然独立，不能靠 SQLite 回滚。若日志已落盘而候选回滚，系统阻止再次提交，保留现场供核验。
3. **运行时依赖方向由函数内导入隐藏。** 基线最大的强连通分量含 87 个模块。另一个由跳过片头相关的两个模块组成。[配置](../../../apps/server/src/quark_vod/infrastructure/config/config.py)的 `apply_runtime_settings` 逐项重绑定全局值，并经 `sys.modules` 更新 STRM 前缀。[播放协调](architecture-round-3.md#旧入口对照)自行持有客户端、并发池和就绪缓存。现有锁和代次保护仍然必要。建议下一轮为一个 API 或 worker 实例提供不可变设置快照和有明确关闭顺序的资源，先验证切换期间旧任务的可见性。
4. **读模型与执行流程互相依赖。** 存储状态（历史路径：`apps/server/src/quark_vod/infrastructure/database/storage_status.py`）直接导入清理 worker 和驱动类。[换源](../../../apps/server/src/quark_vod/engine/transfer/replacement.py)反向导入清理和季偏好。下一步可把保护集、未决引用和可播放记录的只读查询收进明确的查询端口，避免将驱动调用带进 SQLite 事务。
5. **管理台与设备端各自维护异步操作语义。** [影院 hook](../../../apps/admin/src/pages/cinema/useCinema.ts)集中管理搜索、预览、轮询、操作序号和会话代次。[SDK](../../../packages/sdk/src/usecases/playback.ts)有独立的意图日志和选择校验。[设备 API](../../../apps/server/src/quark_vod/api/client/client_api.py)当前只开放能力查询和已保存片库。[v1 契约](../../../contracts/v1/engine.ts)分开定义浏览和播放端口，[Rust 模型](../../../core/crates/vod-models/src/v1.rs)只描述意图。尚无贯通客户端操作 ID、服务端受理、精确文件和媒体版本的写协议。应在开放写能力前先定义这一映射，保留管理员与设备的权限隔离。

## 本轮的写入约束

- [领域判定](../../../apps/server/src/quark_vod/domain/transfer_state.py)和[账本](../../../apps/server/src/quark_vod/infrastructure/database/transfer_ledger.py)仅依赖标准库与领域代码。删除 `engine/matching/identity.py`、通用转存写接口和各路径私有的提交函数。测试专用的异常历史行构造留在 `apps/server/tests/transfer_fixtures.py`，不打入 wheel。
- [保存确认](../../../apps/server/src/quark_vod/engine/transfer/transfer_confirmation.py)在取得提交权后才调用网盘。恢复不持有新提交参数。提交失败记录诊断的同时保留意图，已知任务要有对应任务的明确失败证据。目标 FID 已落库时禁止仅凭失败标签清除。保存及清理入队、换源发布及收据、批量退役及队列各自原子提交。
- [结构测试](../../../apps/server/tests/test_transfer_architecture.py)覆盖函数内导入及 SQL 字面量，不保证识别动态拼接表名。[事务测试](../../../apps/server/tests/test_transfer_ledger.py)用两个独立连接和真实提交故障验证回滚。按全行比较可发现秒级时间戳相同的字段改变，无法发现全部字段变化后又恢复原值的情形。对外部副作用仍须执行作品锁、运行代次、账户和对象归属核验。
- 保留 SQLite schema 4、drive-runtime schema 2、管理接口、设备能力和 SDK 契约。未改认证中间件、CSRF、只写密钥配置、管理员权限边界和 Rust 源码。

## 度量与验收

| 指标 | 基线 | 本轮 |
| --- | ---: | ---: |
| 三张表的运行时写 SQL 所在模块数，不含迁移 | 7 | 1 |
| 生产源码中 `db._conn(` 文本出现次数 | 57 | 49 |
| Python 文件 / 行数 | 180 / 49,069 | 183 / 49,423 |
| 超过 500 / 800 行的 Python 文件 | 31 / 14 | 31 / 14 |
| 函数等非顶层导入 / `global` 语句 | 550 / 33 | 510 / 33 |
| 脚本定义的逆向依赖 | 150 | 141 |
| infrastructure → engine / application → workers | 28 / 9 | 20 / 8 |
| engine → infrastructure / API → engine / API → infrastructure | 109 / 41 / 52 | 109 / 39 / 52 |
| 全图强连通分量数 / 涉及模块数，仅统计环 | 2 / 89 | 2 / 89 |
| 顶层导入环 / 语法错误 | 0 / 0 | 0 / 0 |
| 管理台 TypeScript 文件 / 行数 | 63 / 12,634 | 63 / 12,634 |
| SDK TypeScript 文件 / 行数 | 8 / 390 | 8 / 390 |

前两项按 `apps/server/src/quark_vod` 内 Python 源码另计，其余取自改动前后运行的 `python3 /tmp/ai-work/quark-vod-arch-8h/arch_metrics.py`。逆向边的口径取决于脚本列出的层对。三张表指 `transfers`、`replacement_commits` 和 `cleanup_queue`。最大的 Python 文件仍为 `search_spiders.py`，共 1,572 行。

| 入口 | 文件数 | unittest 通过 | 跳过 |
| --- | ---: | ---: | ---: |
| apps/server/tests | 118 | 1,886 | 13 |
| tests/integration | 11 | 182 | 3 |
| tests/contracts | 1 | 8 | 0 |
| 合计 | 130 | 2,076 | 16 |

以上数据包含独立审查后的三项回归。[换源测试](../../../apps/server/tests/test_source_replacement.py)覆盖发布后释放入口锁失败，以及发布返回丢失且日志补写失败。[播放测试](../../../apps/server/tests/test_playback_coordinator.py)使用独立 SQLite 连接在入口修复前更新原行，核验并发写入保留、未就绪响应和再次修复成功。三项均先复现失败，再通过修复后的验证。

修复后重跑的全部 Python 脚本退出码为 0。另有 `test_name_parser.py` 的 39 个独立检查全部通过。未挂载外部宿主同步脚本和 Hub 源码，分别触发 `test_search_status.py` 与 `test_web_media_proxy.py` 已有的条件跳过。跨语言 SDK 测试与前端构建只读检查均执行。

### 独立审查前的其他验收

SDK 23 项、管理台 319 项通过。前端构建输出与仓库静态目录相同。

wheel、sdist 和受限容器分别通过 19 项安装检查及 10 项账本测试。三个随仓审计脚本在 wheel 安装环境中完成，`post_fix_audit_20261212.py` 的 19 项断言通过。其余两个脚本还会输出历史问题的观察值，脚本正常退出不代表所有历史缺陷消失。未运行 Rust 编译、浏览器 E2E、真实网盘读写或线上部署。

## 复验命令

`T` 表示已登记的独立任务目录，`$T/work` 是仅含项目源码、测试和本机依赖的副本，不含运行数据和相邻宿主工程。Python 每个文件独立进程，三个进程并行，私有临时根权限 0700。下列命令省去结果重定向和汇总。

```bash
export T P=/tmp/ai-work/quark-vod-arch-8h/venv/bin/python
umask 022
mkdir -p "$T/bin" "$T/tmp"
chmod 700 "$T/tmp"
docker run --pull never --rm --network none --user "$(id -u):$(id -g)" \
  --read-only node:22-bookworm-slim cat /usr/local/bin/node > "$T/bin/node"
chmod 700 "$T/bin/node"
cd "$T/work"
printf '%s\n' apps/server/tests/test_*.py tests/integration/test_*.py tests/contracts/test_*.py |
  xargs -P 3 -n 1 bash -ec '
    scratch=$(mktemp -d "$T/tmp/check.XXXXXX")
    mkdir "$scratch/home"
    env -i LANG=C.UTF-8 TZ=Asia/Shanghai PATH="$T/bin:/usr/local/bin:/usr/bin:/bin" \
      HOME="$scratch/home" TMPDIR="$scratch" VOD_BASE_DIR="$scratch/runtime" \
      VOD_TEST_CLIENT_SDK=1 "$P" -BI "$1"
  ' _
docker run --pull never --rm --network none --user "$(id -u):$(id -g)" \
  -e HOME=/tmp -v "$T/work:/work" -w /work node:22-bookworm-slim sh -ec '
    npm run typecheck -w @quark-vod/sdk -w @quark-vod/player -w @quark-vod/ui
    npm test -w @quark-vod/sdk
    npm run typecheck -w @quark-vod/admin
    npm test -w @quark-vod/admin
    npm run lint-format -w @quark-vod/admin
    npm run build -w @quark-vod/admin
    npm run check -w @quark-vod/admin
  '
```

打包使用独立 build 环境，`$T/packwork` 是无历史构建产物的 `apps/server` 副本。依赖 wheel 只放在任务目录中。安装检查仅在临时状态目录和本地回环地址上运行。

```bash
cd "$T"
export TMPDIR="$T" PIP_NO_INDEX=1 PIP_FIND_LINKS="$T/wheels"
export PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
"$T/pkg/bin/python" -BI -m build --no-isolation --outdir "$T/dist" packwork
for kind in whl tar.gz; do
  envdir="$T/installed-$kind"
  python3 -m venv --without-pip "$envdir"
  "$P" -BI -m pip --python "$envdir/bin/python" install --force-reinstall "$T"/dist/*."$kind"
  for test in tests/integration/verify_installed.py apps/server/tests/test_transfer_ledger.py; do
    env -i PATH="$envdir/bin:/usr/local/bin:/usr/bin:/bin" LANG=C.UTF-8 \
      HOME="$T/home" TMPDIR="$T/tmp" VOD_BASE_DIR="$T/tmp/smoke-$kind" QV_TEST_INSTALLED=1 \
      "$envdir/bin/python" -BI "$T/work/$test"
  done
done
cd "$T/work"
for name in automation_integrity_20261213 current_audit_20261212 post_fix_audit_20261212; do
  scratch=$(mktemp -d "$T/tmp/audit.XXXXXX")
  env -i PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 HOME="$scratch" TMPDIR="$scratch" \
    "$T/installed-whl/bin/python" -BI "docs/audit_repros/$name.py" --work-dir "$T"
done
```

受限容器只挂载本轮离线依赖、构建产物和两个测试文件。

```bash
docker run --rm --pull never --network none --read-only --user 10001:10001 \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit=128 --memory=256m --cpus=1 \
  --tmpfs /tmp:rw,exec,nosuid,nodev,size=160m -e HOME=/tmp -e VOD_BASE_DIR=/tmp/check \
  -e QV_TEST_INSTALLED=1 -v "$T/wheels:/wheels:ro" -v "$T/dist:/dist:ro" \
  -v "$T/work/tests/integration/verify_installed.py:/verify.py:ro" \
  -v "$T/work/apps/server/tests/test_transfer_ledger.py:/ledger.py:ro" \
  -w /tmp python:3.12-slim sh -ec '
    python -m venv --without-pip /tmp/checkenv
    python -m pip --python /tmp/checkenv/bin/python install -q --no-cache-dir \
      --no-compile --no-index --find-links /wheels /dist/*.whl
    /tmp/checkenv/bin/python -BI /ledger.py
    /tmp/checkenv/bin/python -BI /verify.py
  '
```
