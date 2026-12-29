# 协作与验证

Quark-VOD 是可移植 Python 服务与同源静态管理工作台。测试使用合成账号、临时数据库和媒体，不依赖真实 Quark/OpenList 账户、私有媒体库、运营者 AI 服务或相邻宿主仓库。部署配置与业务数据不属于源码。

## 开发环境

Python 3.11+；CI 运行 3.11、3.12、3.13。前端使用 Node 22 和 `package-lock.json`；生产无需 Node。按[文档导航](docs/README.md)选择要改的模块，只读对应的现行规范。

```sh
python -m pip install -e 'apps/server[test]'
npm ci
npm run typecheck
npm test
npm run lint-format -w @quark-vod/admin
make web-build web-check
make architecture-test PYTHON=python
make test PYTHON=python
make package PYTHON=python
```

前端安装、Vite 构建和 Chromium 验证可在 One/CI 完成。不要并发修改同一 `node_modules`，不要将开发服务器设为生产服务。`make test` 运行独立 Python 回归，排除两项只适用于旧宿主的测试。

解包后的 sdist 回归可通过 `VOD_HOST_FRESHNESS_SYNC_SCRIPT` 显式指定宿主搜索同步脚本。仅在独立测试进程中使用受信任的本机实现。该脚本不随包分发，缺少它时宿主专项会明确跳过。需要完整回归时先安装前端锁定依赖，再按 `make test` 的独立进程方式运行并检查跳过项。

## 修改约束

修改容器或初始化逻辑时，先用独立标签 `docker build -f deploy/docker/Dockerfile -t quark-vod:ci .` 构建，再运行 `docker compose -f deploy/compose/compose.all-in-one.yml pull openlist pansou` 和 `python3 -B tests/e2e/verify_all_in_one.py --image quark-vod:ci`。回归使用随机名称的全新卷、内部网络和合成账号，不映射端口。初始化后保留卷重建容器，验证登录、片库写入、OpenList 读取、搜索配置及 Worker 心跳，退出时回收测试项目。发行流程在 AMD64 和 ARM64 上分别运行该回归，并把同一份镜像归档和多平台索引对外提供。修改版本需同步 `deploy/scripts/install-compose.sh`、两份 Compose、deploy/docker/Dockerfile 和发行说明。

- 保留身份匹配先于画质排名、精确文件选择、持久 save intent、未知结果恢复和失败感知生命周期；不能将错误枚举当成空目录。
- 维护与云写需要各自 opt-in、Jellyfin 观看/收藏保护、library/work 锁和完整核验；未知保护、命名空间或远端结果保持 fail-closed。
- API/worker 使用同一版本、配置与共享数据目录。工作台复用原共享队列和固定操作 ID，不增加调度器；`manual_run` 不启用计划，`auto_sync` 永久退役。
- 密钥来源显式，不记录秘密、签名媒体 URL 或原始上游响应。真实 Cookie、token、SSH key、账号数据库、私有路径不得进入源码、fixture、日志或包。
- Python 提供方是可信代码，安装/白名单与 JSON 重载分开；对无效/部分结果、请求预算、限流、快照和缓存隔离补回归。
- 新维护操作需固定 ID、服务端范围/schema、只读 prepare、冻结 validation 和受保护 execute，不接收任意路径、URL、命令。

## 网盘驱动插件开发与核验

网盘驱动使用[独立插件契约](docs/drive-plugins.md)：管理员本机目录下每包仅含 `manifest.json` 与 `adapter.py`，`api_version=1`、继承 `MountedDrive`，复用唯一 `TransferService`。它是服务权限下的可信 Python 代码，不能把文件/摘要校验当沙箱；不增加 Web 上传、远程 URL、pip 安装或自动下载依赖入口。搜索 entry point 仍只产候选。

修改加载器需验证只读发现不执行代码、文件归属/权限/符号链接/硬链接/变化拒绝、manifest 与同步方法签名、摘要 CAS、失败不留下可用模块。修改运行状态需验证内建与外部驱动共同受 `active/draining/unloaded` 门禁保护，API/Worker 共享 `flock`，排空不强杀旧调用、旧 generation 不接管新版本、失败保留状态；`busy` 不冒充播放器连接数。

播放回归必须同时证明新 `/media` HEAD/Range 和带 `transfer_id/v` 的 VOD `/clean` 受代次/owner门禁，旧/独立 `/clean` 保留原host白名单。已打开的纯主机字节流可继续，外部OpenList直链不被驱动卸载撤回，不写“强制终止当前视频”的断言。

外部任务 owner 绑定实现摘要；新版本不能自动接管旧任务，恢复旧安装包必须保持原摘要、账号和根路径。完整备份增加 `drive-runtime/` 树和正式维护的插件源码，不删 owner 或运行登记来解除保护，不新增 SQLite migration、同盘多账号池或跨盘换源。

专项入口为 `apps/server/tests/test_drive_plugin_bundle.py` 与 `apps/admin/test/drive-plugins.test.tsx`，另需覆盖接单门禁的跨进程回归及真实 API 的统一 Bearer/CAS。前端用例覆盖只读发现、危险确认取消、busy 禁卸载、冲突保留、成功回调与离页迟到隔离；整批类型、单测、构建和确定性检查继续执行。只用合成插件、临时状态和凭据，不把尚未运行的用例写为通过，不用合成成功代替真实云写和播放。

## 前端实现门禁

业务页面使用 Preact TSX 与 strict 类型；唯一 HTTP 客户端、页面 request scope、会话 epoch 与 sequence key 共同阻止迟到响应。不得恢复旧命令式初始化器、HTML 字符串页面或持久 DOM 状态，也不以 `any` 绕过 API 类型。

保留路由、别名、深链、稳定控件 ID 与全部旧 API 语义。使用共享 Dialog、ResponsiveTable、InlineNotice、ReportViewer、ObiStrip 和 CalibratedGauge。风险确认须说明业务对象、ID/范围、后果和具体动作；reload 未保存输入为 normal，危险修改为 danger。

网盘配置通过 `apps/server/tests/test_drive_admin_api.py` 验证鉴权、只写秘密、CAS、账号/目录绑定与故障保护；`tests/e2e/verify_drive_settings_ui.py` 使用合成接口核验桌面/手机双主题配置交互，不执行真实云写。

配置保存提交读取 revision，409 保留输入；Sources 使用 snapshot fingerprint 的原子 CAS，磁盘格式仍 `{version,nodes}`。通知 token 只写，保存成功清空新输入，发送测试只用已保存配置；429 保留 `Retry-After`，不自动重试。管理 token 仅存内存，退出或重连中止旧请求；旧 401 不影响新会话。

`apps/admin/src/` 是权威，资源只由 `apps/admin/scripts/build.mjs` 生成。先 Vite 构建，再按最终字节 SHA-256 重写相对依赖；Vite 内部 hash 不满足后端契约。当前 10 资源、构建 8–12、API/Hub 上限 32。不得手改 `apps/server/src/quark_vod/static/admin*`、加入内联脚本/样式、使用前导 `/admin-assets/` 或绕过 CSP。

前端变更至少运行：

```sh
make web-typecheck web-test web-build web-check
npm run -w @quark-vod/admin lint-format
```

Python 资源测试检查文件名白名单、最终字节 hash、完整 import 图、无旧资源、无内联脚本/样式、无令牌持久存储与静态版本锚点。不要对压缩空格、变量名或固定 hash 写脆弱断言。源码变更与确定性生成资源一起审阅。

## 浏览器与业务联调

在具备 Playwright 与 `/usr/bin/chromium` 的环境运行，测试自行创建合成数据；不可指向生产凭据或媒体：

```sh
PYTHONPATH=apps/server/src python tests/e2e/verify_unified_ui.py
PYTHONPATH=apps/server/src python tests/e2e/verify_cinema_wiring.py
PYTHONPATH=apps/server/src python tests/e2e/verify_unified_live.py
PYTHONPATH=apps/server/src python tests/e2e/verify_workbench_ui.py
PYTHONPATH=apps/server/src python tests/e2e/verify_workbench_preview_races.py
PYTHONPATH=apps/server/src python tests/e2e/verify_ui_state_races.py
PYTHONPATH=apps/server/src python tests/e2e/verify_drive_settings_ui.py
PYTHONPATH=apps/server/src python tests/e2e/verify_shell_components.py
PYTHONPATH=apps/server/src python tests/e2e/verify_sticky_topbar.py
PYTHONPATH=apps/server/src python tests/e2e/verify_webui_refactor.py
PYTHONPATH=apps/server/src python tests/e2e/verify_navigation_contract.py
PYTHONPATH=apps/server/src python tests/e2e/verify_staging_ui.py
PYTHONPATH=apps/server/src python tests/e2e/verify_transfer_recovery_ui.py
PYTHONPATH=apps/server/src python tests/e2e/verify_storage_governance_ui.py
PYTHONPATH=apps/server/src python tests/e2e/verify_enhance_reports.py
PYTHONPATH=apps/server/src python tests/e2e/verify_workbench_live.py
```

必须保留已有业务断言；只有契约真实变化时才同步 fixture/selector。例如原生 JS confirm 已迁为 `#confirmDialogAccept`，不能删除确认步骤来使测试通过。验证季集联动、冻结预检失效、浏览器前进后退、任务同页深链、列表焦点/滚动、海报降级、切季卸载试播、离页恢复任务、dirty 守卫、CAS 冲突、只写 token、429、Dialog 取消/Escape/焦点回退及迟到响应。

管理表单统一为 `DialogDisclosure` 后，通过 `<id>Trigger` 打开 `<id>Dialog`，关闭使用 `<id>Close`；不要继续以 `details.open` 操纵节点或 AI 编辑。`verify_management_interactions_ui.py` 在桌面/手机双主题下验证草稿、409、保存中关闭、成功回焦、隐藏字段校验、迟到结果/错误、危险确认取消及任务历史；全部写请求由合成 fixture 拦截。

响应矩阵为 6 宽度（1440 / 1024 / 820 / 768 / 390 / 320）× 浅深系统主题 × 11 路由；检查零横向溢出、精细指针桌面 36px / 触屏与窄屏 44px 操作目标、无 pageerror 和浏览器 token 持久化。截图、DOM 检查与真实 API/独立 worker 联调各自必要；fixture 成功不证明云保存、AI、通知送达或用户设备解码。

## 包、CI 与版本

`apps/server/src/quark_vod/__init__.py` 是版本唯一来源，Setuptools、CLI、health/OpenAPI 使用该值。修改版本时同步 deploy/docker/Dockerfile 与 Compose fallback；构建传入 `VOD_VERSION` 和源码 `VCS_REF`，OCI label 应与包一致。开发构建按[源码安装说明](docs/quickstart.md#从源码构建全家桶)使用独立镜像名。保留[卷初始化公共入口](docs/architecture/runtime.md#容器与元数据边界)，对已有的源码构建镜像可单独运行 `python3 -B tests/e2e/verify_all_in_one.py --image quark-vod:ci --init-only`，只在无网络容器的临时内存目录核对两个入口。

运行依赖使用 `apps/server/pyproject.toml` 的兼容范围。sdist 只分发服务端源码、测试、预构建的管理台资源和包元数据。前端源码和工作区锁文件从 Git 获取，在仓库根目录执行 `npm ci` 后运行前端门禁。

包变更需在仓库外新建非 editable venv，分别安装 wheel/sdist，运行 CLI 与 `tests/integration/verify_installed.py`。另用实际安装解释器测试 API/worker：

`make package` 从 `apps/server` 构建 sdist，再从解包后的 sdist 构建 wheel，产物写入根目录 `dist/`。安装态检查要求静态文件集合精确等于当前 manifest 加 HTML/manifest，不仅验证入口可访问。

```sh
/path/to/installed/venv/bin/python -BI /absolute/path/tests/integration/verify_installed.py
PYTHONPATH=apps/server/src python tests/e2e/verify_workbench_live.py --runtime-python /path/to/installed/venv/bin/python
```

容器需验证版本/revision label、UID 10001、只读根、256 MiB、128 PID、capability 与网络/挂载限制下的启动和同源资源；具体验收条件以当前验收文档为准。只包含项目 FFmpeg/ffprobe wrappers，不捆绑第三方 FFmpeg/jq 二进制。

CI 分别运行前端锁定安装/类型/单测/确定性检查、三版 Python 的打包与 sdist 回归、wheel/sdist 仓库外安装和容器启动。一次局部通过不能标记其他门禁完成。

## 发布与交付

1. 更新版本及公开发布说明，保持包、Compose、deploy/docker/Dockerfile 一致。
2. 合并目标源码后，等待该精确 revision 的全部 CI 成功。
3. 只有明确授权发布时才创建并推送对应 `v<version>` annotated tag；不得移动已发布 tag 或覆盖资产。
4. Release workflow 再测试 sdist 回归和两种发行包的仓库外安装，才使用短期 GitHub token 创建 release；受限容器由前述 CI 与独立验收门禁验证。
5. 核对 release 的源码 revision、wheel、sdist 与 `SHA256SUMS`；下载后复核校验和。

不要自动 commit/push、公开发行、切换生产或更换 cron。公开 release 成功不代表宿主已升级。独有成果核对归仓后清理本任务临时副本和缓存；保留现役依赖、业务数据和固定份数回滚材料。部署与实际验证状态另见 `docs/archive/verification/web-ui-acceptance.md`。

多网盘修复回归包括 `test_drive_review_state.py`、`test_drive_review_entries.py`、`test_drive_review_cache.py`、`test_drive_runtime_maintenance.py`。运行这些模块时使用独立临时 BASE_DIR/DATA_DIR，避免导入阶段继承其他进程的旧运行状态；每模块仍单独串行执行。插件 fixture 目录及祖先须满足正式加载器权限约束。运行状态 schema 2 的复制恢复验收同时覆盖 dry-run 零写、显式应用、冻结摘要、旧 token 失效、busy 和损坏状态拒绝。

## 文档维护

先判断变更改变了什么，优先更新已有章节。入口只放简短说明和相对链接，不在多个文件复制同一套规则。

| 信息 | 维护位置 |
| --- | --- |
| 用户操作、安装、升级 | [首页](README.md)、[安装与运维](docs/quickstart.md)及 [user/](docs/user/) |
| 产品目标、视觉、页面行为 | [产品](PRODUCT.md)、[设计](DESIGN.md)、[Web 交互](docs/web/) |
| 当前模块边界、业务规则、跨端数据 | [架构](docs/architecture.md)、[业务主题](docs/domains/)、[公共契约](contracts/README.md) |
| 长期取舍、未交付目标 | [决策记录](docs/development/decisions.md)、[路线图](docs/roadmap/) |
| AI 工作方式 | [公共指引](AGENTS.md)及对应模块的局部指引；其他工具入口引用它们 |
| 特定版本的结果 | [发行记录](docs/releases/)或有复查价值的[历史证据](docs/archive/README.md) |

- 修复优先增加能复现问题的测试。没有长期价值的过程总结留在提交或评审中，不按轮次新增现行文档。
- 方案完成时，把仍有效的规则并入对应主题；未解决项注明状态和后续入口。需要保留的原始报告移入归档，标注时间或版本与适用环境。不要把一次离线通过写成线上承诺。
- 新增现行主题要能从[文档导航](docs/README.md)找到。移动文件时检查入站链接、页内锚点、脚本和发行工作流引用。根目录的产品、设计文件保留工具可读取的格式。
- 从仓库根目录执行 `node tools/check-doc-links.mjs`。它离线检查 Markdown 行内相对链接及常规标题锚点，支持路径中的配对括号，跳过行内代码、围栏代码块和 HTML 注释。外部站点、业务结论和历史行号另行核实。修改检查器后运行 `node --test tools/check-doc-links.test.mjs`。
