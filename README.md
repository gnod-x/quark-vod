# Quark-VOD

Quark-VOD 是可独立部署的夸克网盘点播与影视管理服务：自动多源搜索夸克分享、精确核对电影或剧集季集身份、安全转存单集/单片，并通过稳定的 `/play` 入口与有界 HTTP Range 代理提供流畅播放；同时提供基于 Preact/TypeScript 的同源管理工作台（WebUI V4）。

当前正式版本为 **3.7.0**（SQLite 状态 schema 为 **3**）。本版将 5 组 11 页升级为现代影音站海报墙与极简无框 WebUI 工作台，保留固定左侧栏、浅深设计系统与真实四步点播进度。详见[3.7.0 发行说明](docs/releases/3.7.0.md)。继承 [3.6.5](docs/releases/3.6.5.md) 的受限 DSL、来源多样性早停、公平五槽与全部转存保护。

`dev` 新增独立 `综艺` 分类，按 TMDB 真人秀/脱口秀类型识别，并依据正式分集标题和播出日期匹配“第几期上/下”；旧作品保留原路径。实现边界见[统一影院](docs/unified-cinema.md)与[综艺匹配](docs/share-profile.md#综艺期数上下段与日期)，当前部署状态另见部署环境契约。

`dev` 同时提供[统一资源身份解析与目录确认](docs/source-identity.md)：多语别名组合共享判断，命名不清楚时预览并确认目录/精确文件，支持撤销与跨进程记忆。确认不转存或播放，明确的年份、季号和改编冲突仍拒绝。

影院片库、发现与搜索采用 2:3 海报网格，本地 NFO/追更日历零外网复用海报，并提供六色确定性深色排版封面；详情采用柔和渐变 Hero 与唯一可见选季控件，桌面取消重复页签。管理页统一为无框 24px KPI 与发丝线舒展列表。58 项 Vitest、289 项多视口双主题 Chromium 矩阵、88 项现代舒适度检查通过，18 张截图已逐张人工审阅。视觉与产品契约见 `DESIGN.md`、`PRODUCT.md`。

## 快速开始（推荐：All-in-One 一键全家桶 + WebUI 全配置）

仓库提供开箱即用的 [compose.all-in-one.yml](compose.all-in-one.yml)，内置编排 **Quark-VOD + 夸克调优版 PanSou（15 插件 + 10 TG 频道）+ OpenList**（可选开启自动化 Worker 与 Jellyfin），**无需预先手改 `.env` 或手动写搜索配置文件**：

1. **启动服务**

   ```sh
   docker compose -f compose.all-in-one.yml up -d --build
   ```

   如需同时启用后台自动化任务 Worker 或 Jellyfin 媒体库，可追加 profile：

   ```sh
   docker compose -f compose.all-in-one.yml --profile automation --profile jellyfin up -d --build
   ```

   > 如需从局域网电视/手机访问，可在启动前于 `.env` 中设置 `VOD_PUBLISH_ADDRESS=你的宿主机局域网IP`（默认仅监听 `127.0.0.1`）。

2. **初始化管理员令牌**

   首次打开 `http://127.0.0.1:8099/admin`（若已在 `.env` 配置 `VOD_ADMIN_TOKEN` 则跳过此步）：
   - 页面自动进入「首次部署初始化」向导；
   - 点击「生成 32 位随机强令牌」并复制保存（或自行输入 16 位以上令牌）；
   - 点击「保存令牌并进入配置」，令牌将以 `0600` 权限写入服务端并立即锁定初始化入口，同时自动跳转至管理台配置页。

3. **在 WebUI 一站式完成基础配置**

   - **配置与集成（`#configuration`）**：填写 OpenList 管理员密码、播放器可访问的 `OPENLIST_PUBLIC` 与 `PENDING_BASE_URL`、夸克网盘挂载路径（默认 `/夸克网盘`、播放挂载 `/夸克`），粘贴夸克 Cookie 并验证；需要官方 Skill 转存时，在同页点击「开始官方授权」完成 OAuth；如需刮削或接入 Jellyfin，可在同页填写 TMDB API Key 与 Jellyfin 地址/密钥，随后点击「保存基础配置」与「测试连接」。
   - **搜索源（`#sources`）**：All-in-One 首次启动已自动生成指向 `http://pansou:8888` 的 `/data/data/search.json`，可在页面查看 PanSou 插件/TG 频道实时活性、增删 HTML/JSON/TG/PanSou/Spider 节点并单节点测速，保存即时热生效。

> OpenList 首次启动查看初始管理员密码：
> ```sh
> docker compose -f compose.all-in-one.yml logs openlist | grep -i password
> ```
> 登录 `http://127.0.0.1:5244` 挂载夸克网盘（挂载路径对应 `/夸克网盘`，或在 WebUI 中同步调整）。

## 轻量部署与原生安装

- **仅部署 Quark-VOD 核心服务**（已有独立 OpenList / PanSou）：使用 [docker-compose.yml](docker-compose.yml)：
  ```sh
  docker compose up -d --build
  ```
  搜索配置文件持久保存在 `/data/data/search.json`，可直接在 WebUI `#sources` 编辑保存，不再受只读挂载限制。
- **Linux 原生 Python 安装**（Python 3.11+）：
  ```sh
  python3 -m venv .venv
  .venv/bin/python -m pip install .
  VOD_BASE_DIR="$PWD/var" VOD_SEARCH_CONFIG="$PWD/var/data/search.json" \
    .venv/bin/quark-vod --host 127.0.0.1 --port 8099
  # 如需独立后台任务 Worker（使用同一配置与数据目录）：
  VOD_BASE_DIR="$PWD/var" .venv/bin/quark-vod jobs worker --execute
  ```

详细部署、环境变量、`_FILE` 凭据挂载及备份回滚说明见 [安装、配置与运维](docs/quickstart.md)。

## 主要能力

- **多源搜索与热重载**：内置 `pansou`、`html`、`json`、`tg_web`、`fongmi`、`spider` 六类提供方。自研 Spider 适配层统一搜索和详情协议，当前实现 PanWebShare、CMS JSON、CMS XML；支持按节点超时、熔断器、24h 成功率统计及 PanSou 侧车实时活性展示。Spider 配置选择白名单适配器，不执行远程 Jar 或脚本；配置采用不可变快照与 fingerprint revision 并发保护，热更新即时生效。
- **严谨身份校验与精确转存**：先核验片名、年份、季集、多语别名与版本（如导演剪辑版/重制版冲突），再按画质/大小择优；转存前记录持久 `save_intent`，超时或中断可安全恢复而非盲目重复写入。
- **稳定流式播放与换源**：支持 `/play` 稳定 STRM 入口、`/media` 有界 MP4 Range 缓存与 `/clean` 流式清理；换源遵循“先验证激活新源，确认后再清理旧源”事务边界。
- **同源 WebUI V4 工作台**：基于 **Vite 8 + Preact + TypeScript strict**，构建为 10 个带内容 SHA-256 的同源静态资源（9 JS + 1 CSS），由 FastAPI 配合严格 CSP 直接托管，**生产环境无需运行 Node**。固定侧栏、浅深主题、影院双栏/四步进度及 KPI 覆盖影视/待定、增强维护（冻结预检与确认）、任务中心、空间保护、配置/搜索源/通知/诊断 5 组 11 页。
- **默认保守安全边界**：所有自动定时计划、AI 解析、Jellyfin 接入与破坏性删除维护默认关闭；管理员令牌仅存浏览器内存，所有私有密钥在服务端以 `0600` 原子持久化，接口响应从不回显真实密钥。

## 文档索引

- [安装、配置与运维](docs/quickstart.md)：All-in-One、独立 Compose、原生安装与备份升级指南
- [系统架构说明](docs/architecture.md)：搜索、转存、状态库、存储边界与同源工作台架构
- [转存失败与人工恢复](docs/transfer-recovery.md)：明确拒绝重试、未知提交核验与保留旧任务的隔离恢复
- [搜索插件与存储边界](docs/plugins.md)：搜索节点 JSON 规范、协议与 `RemoteStore` 契约
- [多网盘公共流程](docs/multi-drive.md)：公共转存服务、夸克适配器、按盘分发与后续接入边界
- [自动化与任务中心](docs/automation.md)：独立 Worker 调度、模型路由与任务队列
- [安全边界](SECURITY.md)：认证范围、初始化锁定、`/clean` 代理边界与密钥保存规则
- [通知设置](docs/notification-settings.md)：Telegram 私密设置与测试冷却机制
- [前端开发说明](web/README.md) · [产品说明](PRODUCT.md) · [设计规范](DESIGN.md) · [协作与验证](CONTRIBUTING.md)

## 开发与验证

```sh
python -m pip install -e '.[test]'
cd web && npm ci && npm run lint-format && npm run typecheck && npm test && npm run build && npm run check
cd ..
make test
python -m build --sdist --wheel
```

运行态与浏览器回归要求详见 [协作与验证](CONTRIBUTING.md)。仓库只包含项目自研封装代码，不捆绑第三方 `ffmpeg` / `jq` 二进制。

## 许可

基于 [MIT](LICENSE) 协议开源。第三方组件许可信息见 [NOTICE](NOTICE)。
