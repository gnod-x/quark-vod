# Quark-VOD

Quark-VOD 是可独立安装的夸克点播与影视管理服务：发现分享、核对电影或季集身份、精确保存单个文件，并通过稳定播放入口和有界 HTTP Range 路径提供媒体。可使用 Python 包或 Docker 运行，不要求特定家庭服务器目录。

当前源码版本为 **3.4.0a2**，SQLite 状态 schema 保持 **3**。这是开发候选版本；隔离验收、本机部署与公开发行分别记录，源码版本号不代表这些步骤已完成。实际状态见[验收记录](docs/web-ui-acceptance.md)。

## 主要能力

- 内置 HTML、JSON、Telegram Web Preview（`tg_web`）和 PanSou 搜索提供方，节点独立配置，具备请求预算、连接复用与断路器诊断。
- 搜索配置采用不可变快照；有效重载只影响新请求，无效配置保留上一有效快照。管理页保存还校验读取时的配置 revision，防止覆盖其他编辑者。
- 先校验作品、年份、季集和版本身份，再比较画质与大小；名称中的 4K 不等于已验证画质。
- 保存前记录持久 intent；上游超时或结果不明时先恢复原操作，不盲目重复云写。
- 精确文件选择、可选伴随字幕、版本隔离、侦察与写入账号分离，以及先验证激活新源再清理旧源的换源流程。
- 稳定 `/play` STRM 入口、有界媒体缓存，以及可选下一集预取和 Telegram/Bark/企业微信/Webhook 通知。
- Bearer 保护的同源 Web 工作台，覆盖影视、增强维护、任务中心、空间与保护、设置与诊断五组 11 页。
- 服务端登记作品范围、冻结只读预检、显式确认、幂等排队、阶段报告与合作取消；所有维护仍服从原有保护。

服务可以在未配置 Quark/OpenList/搜索源时启动，但健康响应只说明 HTTP 服务可达。搜索需要已启用且可达的提供方；保存新文件需要 Quark 授权和 OpenList；播放已保存对象需要现有状态与服务端、播放器均可达的存储地址。独立模式不生成 STRM，启用 Jellyfin 时仅使用已有且身份匹配的映射。

## WebUI V2 与运行职责

前端权威源码位于 `web/src/`，采用 **Vite 8 + Preact + TypeScript strict**。`npm ci`、类型检查、Vitest 和构建只发生在开发/CI；生产继续由 Python API 直接提供静态 HTML、JS 和 CSS，**没有生产 Node 进程**。

Vite 输出经过 `web/scripts/build.mjs` 再处理：按依赖顺序重写相对 import，以文件最终字节的 SHA-256 前 12 位命名，生成确定性 manifest。当前产物为 10 个资源；构建门禁限定 8–12 个，API/Hub 白名单上限仍为 32。所有页面资源均以相对 `admin-assets/` 引用，兼容 `/services/vod/` 等同源反代前缀。

管理令牌仅留在页面内存，提交后清空输入。退出或重连中止旧请求并隔离旧会话响应；配置页有未保存离开守卫与版本冲突保护。影院分片库/详情两态，切作品或季集清理旧试播，未结束任务可在切页后恢复完整作品与任务上下文。网页试播仅接受同源 `/play`，正式播放、音轨字幕选择和观看进度仍由 Jellyfin2 客户端负责。

API 不会启动自动化 worker。需要任务执行时，API 与独立 worker 必须使用同一安装版本、配置和数据目录；工作台操作复用原共享队列，最多两个执行槽。

```sh
quark-vod serve --env /path/to/private.env
quark-vod jobs --env /path/to/private.env worker --execute
```

所有定时任务、AI、Jellyfin 和破坏性维护默认关闭。显式 `manual_run:true` 只执行一次，不启用计划；`auto_sync` 永久退役，不能重新启用或人工运行。暂停的夜间计划不会因升级或打开网页恢复。通知页的 Telegram Bot token 保留私密只写更新流程，其余 AI/Jellyfin 等密钥继续来自显式环境或文件。

详见[统一职责](docs/unified-cinema.md)、[自动化](docs/automation.md)、[维护操作](docs/workbench-operations.md)、[手动阶段](docs/workbench-manual-stages.md)、[偏好](docs/workbench-preferences.md)和[前端开发](web/README.md)。

## 安装

Docker 需要 Engine 与 Compose v2；Python 原生安装支持 Linux/Python 3.11+。按[安装与配置](docs/quickstart.md)创建私密环境文件，先设置 `VOD_ADMIN_TOKEN` 或 `VOD_ADMIN_TOKEN_FILE`，再配置实际播放器可达的 OpenList 与 Quark-VOD 地址。

Compose 默认从源码构建镜像，镜像标签不表示公共仓库已有该镜像。默认仅绑定 loopback，以非 root 身份、只读根文件系统、256 MiB 内存运行，持久状态使用独立卷。可通过 `docker compose --profile automation up -d` 显式启用 worker；默认仅启动 API。

原生默认数据根为 `./var`，可用 `VOD_BASE_DIR` 指定。只有显式设置 `VOD_ENV_FILE` 才读取对应环境文件；Docker 示例中的 OpenList 地址不能原样用于原生 Linux。`.env`、Cookie、密钥、账号数据库及私有路径均不得提交。

现有部署升级前应阅读[备份与回滚](docs/quickstart.md#升级备份与回滚)和[统一迁移](docs/unified-migration.md)：停止旧写入方，验证 SQLite online backup，再切换 API 与 worker。不得用旧完整数据库覆盖备份之后的用户活动。

## 搜索提供方

源码安装可从 `examples/search.example.json` 复制私密配置，设置 `VOD_SEARCH_CONFIG`，按[提供方指南](docs/plugins.md)启用自己信任的节点。Compose 挂载完整 `examples/` 目录至 `/config` 并读取 `/config/search.json`；wheel 不含运营者配置，必须显式提供路径。

内置提供方不需要安装额外 Python 插件。PanSou 服务需另行部署，配置节点不会代为启动它。可信 Python 提供方可通过 `quark_vod.search` entry point 与 `VOD_SEARCH_PLUGINS` 白名单接入；安装新 Python 代码需要重启进程，仅修改现有节点 JSON 可直接重载。

`GET /api/admin/plugins/config` 返回 snapshot fingerprint revision；V2 保存提交同一 revision。服务端在注册表锁内比较并原子替换，冲突返回 409，页面保留输入。旧客户端未提交 revision 的既有请求仍兼容，磁盘格式仍为 `{version,nodes}`。

## 通知与外部集成

通知页可保存 Telegram Bot token 与数字 chat ID，已有 token 不回显，留空保留；保存成功清空新输入，发送测试是独立动作。429 显示 `Retry-After`，页面不自动重试。保存前沿用显式环境/文件配置；保存后私密持久设置接管 Telegram 与观看提醒开关，Bark、企业微信和 Webhook 保持各自配置。心愿单接收机器人仍独立启用。见[通知设置](docs/notification-settings.md)。

Hub 是家庭服务入口；Jellyfin2、OpenList、FFmpeg、TMDB、Quark、IPTV/EPG 和第三方弹幕各有独立职责。页面链接或能力目录可见不代表外部服务、云写、通知送达或实际设备播放已验收。

## 开发与验证

```sh
python -m pip install -e '.[test]'
cd web
npm ci
npm run typecheck
npm test
npm run lint-format
cd ..
make web-build web-check
make test
python -m build --sdist --wheel
```

Node 22 用于前端工具链；无 Node 的运行环境可以直接安装包含已生成资源的 wheel/sdist。离线 sdist Python 回归不会因为没有 `node_modules/vite` 强制重建前端。CI 会先安装锁定前端依赖，再验证类型、单测、确定性资源；Python、独立安装、容器和浏览器检查各自证明不同边界，不能互相代替。

更多要求见[架构](docs/architecture.md)、[协作与验证](CONTRIBUTING.md)和[安全边界](SECURITY.md)。仓库只包含项目封装脚本，不捆绑第三方 FFmpeg/jq 二进制。

## 许可

[MIT](LICENSE)。第三方依赖保留其原有许可，见 [NOTICE](NOTICE)。
