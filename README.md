# Quark-VOD

Quark-VOD 是可独立部署的多网盘点播与影视管理服务：多源搜索分享，精确核对电影或剧集身份，按所选网盘安全转存单集/单片，并通过稳定的 `/play` 入口、有界 HTTP Range 代理及同源 WebUI 管理片源。作品识别、选集、保存意图、恢复和换源共用一套 `TransferService`，各网盘只实现自己的底层协议。

**[4.0.0 发行说明](docs/releases/4.0.0.md)** · [安装与排错](docs/quickstart.md) · [3.7 升级与回滚](docs/unified-migration.md) · [架构与验证](docs/refactor-4.0.md)

本版使用 SQLite schema 4。除夸克外，还提供阿里云盘、115、天翼云盘和百度网盘的适配器。四个新增网盘默认关闭，仅完成合成协议与流程测试，尚未验证真实账号保存、删除或设备播放。详见[多网盘公共流程](docs/multi-drive.md)。

4.0 同时支持[本机网盘驱动插件](docs/drive-plugins.md)：管理员放置已审阅的 `manifest.json` 与 `adapter.py`，WebUI 只读发现并显式加载；内建和外部驱动统一停止接单、等待在途操作后卸载。驱动接单状态与账号启用分别管理，插件仍复用公共转存层，无 Web 上传或远程安装入口。卸载不撤回已打开的主机字节流、旧/独立 clean 链接或外部 OpenList 直链，完整播放边界见插件文档。

综艺支持用片名加季号搜索，按期数选择正片、上中下段和附加内容。追更可选仅正片、正片和加更或全部内容。网盘先更新时，可点「检查新一期」查看待确认的节目。原有片库目录和 Jellyfin 季集号保持不变。详见[综艺选期与追更](docs/variety.md)。

开启 Jellyfin 集成与维护后，追更会使用本轮分季资料为已收录的分集补图。每日维护优先检查在看的剧，再分批处理历史缺图。系统保留已有图片，等 TMDB 提供剧照后再下载，并通过 Jellyfin 确认。详见[分集剧照补全](docs/automation.md#分集剧照补全)。

4.0 提供[统一资源身份解析与目录确认](docs/source-identity.md)：多语别名组合共享判断，命名不清楚时预览并确认目录/精确文件，支持撤销与跨进程记忆。确认不转存或播放，明确的年份、季号和改编冲突仍拒绝。

工作台的「我的片库」可以搜索全部已映射且有有效 TMDB 身份的本地作品，支持按类型、年份、片名或转存状态筛选和排序。「今日」合并在看与最近保存。「我的追更」按季列出在看作品，详情可加入或取消追更。日历默认显示有效排期，也可展开全部日历查看完结季。操作说明见[影院片库与追更](docs/unified-cinema.md#影院片库与追更)。

「一键智能点播」会优先核对当前季集和版本的已转存文件。远端确认可用时跳过外部搜源和 AI 重排。需要查看其他候选或换源时可用「手动查源」。界面契约见 `DESIGN.md`、`PRODUCT.md`，离线验收见 [WebUI 验收记录](docs/web-ui-acceptance.md)。

## 全新安装

使用 Linux AMD64 或 ARM64、Docker Engine 和 Compose v2.24 以上。默认只在宿主机回环地址发布 8099 和 5244，首次设置时请保持本机访问。已有数据的用户请先读[升级与恢复](docs/unified-migration.md)，保留原项目名、卷、账号和路径。3.7.0 不能打开升级后的数据库。

在一个没有 `quark-vod` 子目录的位置下载[安装脚本](deploy/scripts/install-compose.sh)，审阅后执行。脚本会新建目录、核对编排文件、获取正式镜像并启动 Quark-VOD、OpenList 和 PanSou。无需先安装 Python、Node 或手写 `.env`。

```sh
curl -fL https://github.com/gnod-x/quark-vod/releases/download/v4.0.0/install-compose.sh -o install-compose.sh
sh install-compose.sh
cd quark-vod
```

镜像为 `ghcr.io/gnod-x/quark-vod:4.0.0`。注册表无法拉取时，脚本自动获取同版本对应架构的 Docker 归档，校验 SHA-256 后导入。仍需能拉取 OpenList 和 PanSou。也可[手动下载、从源码构建或添加 Worker 和 Jellyfin](docs/quickstart.md)。

### 第一次点播

1. 打开 [工作台](http://127.0.0.1:8099/admin)，创建并保存独立的管理员令牌。向导会进入「配置与集成」。
2. 在 [OpenList](http://127.0.0.1:5244) 登录并修改初始密码。在服务器上私下查看 OpenList 首次启动日志取得初始密码，勿分享日志。挂载夸克到 `/夸克网盘`，确认同一账号下有可写的 `点播` 子目录。
3. 在工作台「连接 OpenList」填写管理员凭据。新装可共用默认读写挂载，在「夸克账号 Cookie」保存并验证同一账号的授权。使用其他盘时请按下表单独配置。
4. 在「TMDB / Jellyfin」填写自己的 TMDB API Key 以使用影院片名搜索、剧照和季集资料。原始分享搜索可不配 TMDB。搜索源已预置 PanSou，仍需网络可达。
5. 保存并测试连接，选一部有权播放的作品试播。电视、手机或其他设备访问时需[设置局域网地址](docs/quickstart.md#局域网与容器内下载)。

## 支持的网盘与接入

| 网盘 | 账号授权 | 目录与恢复边界 |
| --- | --- | --- |
| 夸克 | Cookie；可选官方 OAuth/Open API | 沿用原配置与精确任务恢复 |
| [阿里云盘](docs/providers/alipan.md) | 原生 refresh token、真实账号核验与设备签名 | 原生目录 ID、异步任务；轮换凭据只对私密配置做 CAS 保存 |
| [115](docs/providers/p115.md) | 官方 access token + 同账号网页 Cookie | 原生目录 ID；接收结果未知时只查原目标，不虚构任务查询 |
| [天翼云盘](docs/providers/cloud189.md) | 已登录网页 Cookie | 原生目录 ID、批任务与精确目标核验 |
| [百度网盘](docs/providers/baidu.md) | 已登录网页 Cookie | `root_id` 填网盘内绝对路径，如 `/点播`，不是 fs_id 或 OpenList 路径 |

四个新增网盘默认禁用，每盘当前支持一个账号。配置页及 `/api/admin/drives` 采用 revision/CAS，凭据只写不回显；也可用 `VOD_DRIVE_<ID>_<FIELD>` 与字符串字段对应的 `_FILE` 配置。阿里只从环境/外部文件提供的 refresh token 不会自动写回，需由运维更新来源。授权、字段、账号绑定和恢复限制见[多网盘文档](docs/multi-drive.md)。

备份必须同时保留主库的 WAL-aware 快照、已有的 `DATA_DIR/drive-settings.json`、整个 `DATA_DIR/drive-owners/` 与 `DATA_DIR/drive-runtime/`、`DATA_DIR/.drive-runtime-initialized`、已登记插件的原安装包，以及原有配置、凭据来源和 STRM/NFO。新任务的 owner 绑定账号、根目录及挂载，另记录提交时的父目录摘要与回读的目标对象证据。历史夸克无 owner 可兼容读取，禁止删除。其他盘已有远端对象或未决意图却缺绑定时停止。不能删绑定解锁。数据库绝对路径参与绑定目录摘要，恢复时保留原路径关系。外部任务还绑定 adapter 实现摘要，新版本不能自动接管旧任务；可按插件文档重新加载原安装包恢复。运行锁 schema 2 的复制恢复及旧 schema 1 迁移须在停止全部写者后使用[离线锁重绑命令](docs/drive-plugins.md#离线重建锁绑定)。

## 轻量部署与原生安装

- **仅部署 Quark-VOD 核心服务**（已有独立 OpenList / PanSou）：使用 [deploy/compose/docker-compose.yml](deploy/compose/docker-compose.yml)：
  ```sh
  docker compose -f deploy/compose/docker-compose.yml up -d --build
  ```
  搜索配置文件持久保存在 `/data/data/search.json`，可直接在 WebUI `#sources` 编辑保存，不再受只读挂载限制。
- **Linux 原生 Python 安装**（Python 3.11+）：
  ```sh
  python3 -m venv .venv
  .venv/bin/python -m pip install ./apps/server
  VOD_BASE_DIR="$PWD/var" VOD_SEARCH_CONFIG="$PWD/var/data/search.json" \
    .venv/bin/quark-vod --host 127.0.0.1 --port 8099
  # 如需独立后台任务 Worker（使用同一配置与数据目录）：
  VOD_BASE_DIR="$PWD/var" .venv/bin/quark-vod jobs worker --execute
  ```

详细部署、环境变量、`_FILE` 凭据挂载及备份回滚说明见 [安装、配置与运维](docs/quickstart.md)。

## 主要能力

- **多源搜索与热重载**：内置 `pansou`、`html`、`json`、`tg_web`、`fongmi`、`spider` 六类提供方。自研 Spider 适配层统一搜索和详情协议，当前实现 PanWebShare、CMS JSON、CMS XML；支持按节点超时、熔断器、24h 成功率统计及 PanSou 侧车实时活性展示。Spider 配置选择白名单适配器，不执行远程 Jar 或脚本；配置采用不可变快照与 fingerprint revision 并发保护，热更新即时生效。
- **统一身份与多盘精确转存**：先核验片名、年份、季集、多语别名及版本，再按画质/大小择优。各盘保存前复核原文件身份，只提交一个文件；公共层持久化 `save_intent`，超时或中断先核对原任务/原目标，禁止盲目重发。
- **稳定播放与同盘换源**：`/play`、`/media` 与清理按持久网盘及账号绑定分发；同盘换源先验证激活新源，确认提交后再精确清理旧源。跨盘换源仍拒绝。
- **同源 WebUI V4 工作台**：基于 **Vite 8 + Preact + TypeScript strict**，构建为 10 个带内容 SHA-256 的同源静态资源（9 JS + 1 CSS），由 FastAPI 配合严格 CSP 直接托管，**生产环境无需运行 Node**。固定侧栏、浅深主题、影院双栏/四步进度及 KPI 覆盖影视/待定、增强维护（冻结预检与确认）、任务中心、空间保护、配置/搜索源/通知/诊断 5 组 11 页。
- **默认保守安全边界**：所有自动定时计划、AI 解析、Jellyfin 接入与破坏性删除维护默认关闭；管理员令牌不会保存在浏览器，管理页使用带 30 天空闲期限的 HttpOnly 会话 Cookie，所有私有密钥在服务端以 `0600` 原子持久化，接口响应从不回显真实密钥。

MKV 默认沿用原播放路径。确认挂载支持精确 Range 后，可在服务环境中启用 `VOD_MKV_RANGE_CACHE=1`。启用后，已登记的 MKV 复用 MP4 的分块缓存，详见[播放模式](docs/architecture.md#播放模式)。管理员可手动执行[夸克历史归属核查和锁维护](docs/transfer-recovery.md#夸克历史归属核查)。缺少历史目标 FID 时默认拒绝回填。仅在确认对象归属后，才可用 `--adopt-legacy` 预检并以同批摘要确认写入。

## 文档索引

- [跨平台项目结构](CROSS_PLATFORM_PLAN.md#21-仓库布局与依赖)：[公共契约](contracts/README.md)、[客户端 SDK](packages/sdk/README.md)、[Rust 共享核心](core/README.md) 与各应用的开发边界。

- [安装、配置与运维](docs/quickstart.md)：All-in-One、独立 Compose、原生安装与备份升级指南
- [私密文件与故障恢复](docs/architecture.md#私密文件与故障恢复)说明运行卷条件、写入顺序和未知结果的核验方式。

- [系统架构说明](docs/architecture.md)：搜索、转存、状态库、存储边界与同源工作台架构
- [转存失败与人工恢复](docs/transfer-recovery.md)：明确拒绝重试、未知提交核验与保留旧任务的隔离恢复
- [搜索插件与存储边界](docs/plugins.md)：搜索节点 JSON 规范、协议与 `Drive` 契约
- [多网盘公共流程](docs/multi-drive.md)：共享状态机、五盘适配、默认禁用、私密配置、账号绑定与验证边界
- [网盘驱动插件与热插拔](docs/drive-plugins.md)：本机可信安装包、只读发现、接单排空、版本摘要与旧任务恢复
- [自动化与任务中心](docs/automation.md)：独立 Worker 调度、模型路由与任务队列
- [安全边界](SECURITY.md)：认证范围、初始化锁定、`/clean` 代理边界与密钥保存规则
- [通知设置](docs/notification-settings.md)：Telegram 私密设置与测试冷却机制
- [前端开发说明](apps/admin/README.md) · [产品说明](PRODUCT.md) · [设计规范](DESIGN.md) · [协作与验证](CONTRIBUTING.md)

## 开发与验证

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

运行态与浏览器回归要求详见 [协作与验证](CONTRIBUTING.md)。仓库只包含项目自研封装代码，不捆绑第三方 `ffmpeg` / `jq` 二进制。

## 许可

基于 [MIT](LICENSE) 协议开源。第三方组件许可信息见 [NOTICE](NOTICE)。
