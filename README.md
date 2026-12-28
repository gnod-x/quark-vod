# Quark-VOD

Quark-VOD 是一套可自托管的多网盘影视工作台。你可以在浏览器里找片、选集、核对文件，再将选中的单片或单集保存到自己的网盘。可以独立点播，也可以配合 Jellyfin 管理片库和追更。

**[全新安装](#全新安装)** · [升级与回滚](docs/user/unified-migration.md) · [文档导航](docs/README.md) · [4.0.0 发行说明](docs/releases/4.0.0.md)

默认使用夸克。阿里云盘、115、天翼云盘和百度网盘适配器默认关闭，目前只完成合成协议与流程验证，尚未验证真实账号保存、删除或设备播放。服务面向可信内网或受保护的网关，部署前请看[安全说明](SECURITY.md)。

## 全新安装

使用 Linux AMD64 或 ARM64、Docker Engine 和 Compose v2.24 以上。默认只在宿主机回环地址发布 8099 和 5244，首次设置时请保持本机访问。已有数据的用户请先读[升级与恢复](docs/user/unified-migration.md)，保留原项目名、卷、账号和路径。3.7.0 不能打开升级后的数据库。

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

四个新增网盘默认禁用，每盘当前支持一个账号。配置页及 `/api/admin/drives` 采用 revision/CAS，凭据只写不回显；也可用 `VOD_DRIVE_<ID>_<FIELD>` 与字符串字段对应的 `_FILE` 配置。阿里只从环境/外部文件提供的 refresh token 不会自动写回，需由运维更新来源。授权、字段、账号绑定和恢复限制见[多网盘文档](docs/domains/multi-drive.md)。

**迁移前请备齐[完整恢复集](docs/quickstart.md#多网盘完整恢复集)。** 只复制数据库不足以恢复网盘归属。保留原路径和账号；复制运行目录后按[离线锁重绑步骤](docs/drive-plugins.md#离线重建锁绑定)核验，不要删除绑定解锁。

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

## 日常使用

- [片库与追更](docs/domains/unified-cinema.md#影院片库与追更)：查看最近保存和在看作品，按季订阅。[综艺](docs/domains/variety.md)可按期数、上下段和附加内容选片。
- [查源与确认](docs/domains/source-identity.md)：智能点播优先核对已保存的文件；需要挑选其他版本时用手动查源。目录确认本身不发起转存或播放。
- [转存恢复](docs/domains/transfer-recovery.md)：保存超时先核验原任务和目标，不要反复提交。同盘换源在新源可用后切换，不支持跨盘换源。
- [播放模式](docs/architecture/playback.md#播放模式)：MKV 默认沿用原播放路径；确认挂载支持精确 Range 后再启用分块缓存。
- [自动化](docs/domains/automation.md)：计划任务、AI 解析、Jellyfin 接入与破坏性维护默认关闭。追更和日更可按需[补充分集剧照](docs/domains/automation.md#分集剧照补全)。

## 参与开发

从[贡献指南](CONTRIBUTING.md)了解环境与测试，或按[系统架构](docs/architecture.md)定位模块。当前运行的是 Python 服务端和 Web 工作台；[跨平台路线图](docs/roadmap/cross-platform.md)区分已有公共能力与尚未交付的设备端。

## 许可

基于 [MIT](LICENSE) 协议开源。第三方组件许可信息见 [NOTICE](NOTICE)。
