# 安装、配置与运维

本页适用于 Quark-VOD **4.0.0**，SQLite schema 4。全家桶支持 Linux AMD64 和 ARM64，使用 Docker Engine 与 Compose v2.24 或更高版本。独立 Python 部署需要 3.11 或更高版本。已有部署先完成[备份与升级核对](unified-migration.md)。

## 全家桶一键启动 + WebUI 初始化（推荐）

[首页](../README.md#全新安装)提供首次安装脚本。仅在新的目录中使用，脚本检测到同名项目或目录就会停止。以下为手动安装步骤，在新的 `quark-vod` 目录中执行。

```sh
set -eu
release=https://github.com/gnod-x/quark-vod/releases/download/v4.0.0
curl -fLO "$release/compose.all-in-one.yml"
curl -fLO "$release/SHA256SUMS"
grep '  compose.all-in-one.yml$' SHA256SUMS | sha256sum -c -
if ! docker pull ghcr.io/gnod-x/quark-vod:4.0.0; then
  arch=$(docker version --format '{{.Server.Arch}}')
  archive="quark-vod-4.0.0-linux-$arch.tar.gz"
  curl -fLO "$release/$archive"
  awk -v name="$archive" '$2 == name' SHA256SUMS | sha256sum -c -
  docker load -i "$archive"
fi
docker compose -f compose.all-in-one.yml up -d --no-build --wait
docker compose -f compose.all-in-one.yml ps -a
```

首次启动时 `init-volumes` 退出码 0 属于正常结果。OpenList 健康后才启动点播 API。默认预置 `pansou_local` 并连接 `http://pansou:8888`。后台任务与 Jellyfin 可按需启动。

```sh
docker compose -f compose.all-in-one.yml --profile automation --profile jellyfin up -d --no-build --wait
```

额外容器启动后仍需手动配置媒体库、API Key、Jellyfin 数据库挂载和任务计划。维护和自动清理默认关闭。全家桶的 API 和 Worker 共享相同状态卷、片库卷、OpenList 地址和挂载配置。

### 初始化和排错

- 浏览器在宿主机打开 `http://127.0.0.1:8099/admin`，创建并妥善保存管理员令牌。预设 `VOD_ADMIN_TOKEN` 优先于向导。远程管理可先通过受信任的本地端口转发访问，避免将未初始化入口暴露给他人。
- 首次安装在服务器私下查看 `docker compose -f compose.all-in-one.yml logs openlist` 中的初始管理员密码，及时登录 `http://127.0.0.1:5244` 并修改。勿复制到工单、截图或公共日志。
- 在 OpenList 挂载自己的夸克网盘，默认使用 `/夸克网盘` 和 `/夸克网盘/点播`。确认该目录可写。在工作台填写 OpenList 管理员账号、密码，保存并验证同一网盘账号的 Cookie。单挂载时可以在「夸克挂载与播放」把写入路径复制到播放路径，检查后手动保存。双挂载请分别填写，保留已有绑定。
- 「配置与集成」中的 TMDB Key 用于影院片名搜索、作品身份和季集资料。缺少它时，原始分享搜索仍可使用，影院搜索可能返回 503。其他四盘的授权不复用夸克 Cookie，详见[多盘接入](multi-drive.md)。
- 连接检测、搜索、转存和实际播放应分别验证。先检测 OpenList 与网盘，再在「搜索源」核对 PanSou 联网情况。选择有权使用的媒体，核对剧集和目标文件后试播。
- 若初始化失败，运行 `docker compose -f compose.all-in-one.yml logs init-volumes`。仅空且 root 拥有的两个卷根会交接属主。已有数据、属主不符或目录缺少权限时，先停写、核实映射与备份。OpenList 数据目录要求 UID 1001，片库要求 UID 10001，属主需有读写和搜索权限。避免递归改权限或删除卷。

### 局域网与容器内下载

全家桶默认仅本机访问。完成两端初始化后，在编排文件同目录的 `.env` 设置 `VOD_PUBLISH_ADDRESS` 为宿主机的局域网 IPv4 地址。按需设置 `OPENLIST_PORT`、`VOD_PORT`。重新执行 `docker compose -f compose.all-in-one.yml up -d --no-build --wait`。在工作台核对播放器地址和点播对外地址，WebUI 已保存的值优先于环境默认值。通过反向代理访问时显式填写播放器可达的完整地址。不要把管理端口直接开放给公网。

| 设置 | 全家桶新装行为 |
| --- | --- |
| `OPENLIST_API` | API 和 Worker 均通过 `http://openlist:5244` 访问同一服务 |
| `OPENLIST_PUBLIC` | 提供给终端的 OpenList 地址，随发布 IP 与 5244 映射端口生成 |
| `PENDING_BASE_URL` | 提供给播放器的点播基址，随发布 IP 与 8099 映射端口生成 |
| `VOD_OPENLIST_INTERNAL_DOWNLOADS` | 全家桶默认开启，服务端探测与代理使用内部下载地址。独立模式默认关闭，此时播放器地址也须对服务端可达 |

已有双挂载或自定义代理部署升级前请显式保留旧 `QUARK_PLAY_MOUNT`、`QUARK_PLAY_ROOT` 和公开地址。需要经原代理下载时设置 `VOD_OPENLIST_INTERNAL_DOWNLOADS=false`。同一服务的内部和外部路径前缀可以不同，均须指向相同的播放挂载。

### 从源码构建全家桶

从仓库根目录执行，使用独立本地镜像标签。新建部署和后续重启都沿用相同配置。切换到正式镜像前核对已保存数据与版本。

```sh
export QUARK_VOD_IMAGE=quark-vod-local
docker compose -f deploy/compose/compose.all-in-one.yml build quark-vod
docker compose -f deploy/compose/compose.all-in-one.yml up -d --no-build --wait
```

## 部署前准备（仅核心服务模式）

- Docker Engine 与 Docker Compose v2；或者 Linux、Python 3.11+，用于原生安装。
- 从 Git 仓库检出源码并进入包含 `deploy/compose/docker-compose.yml`、`deploy/docker/Dockerfile` 和 `apps/server/pyproject.toml` 的根目录。
- 搜索需至少一个已启用且网络可达的搜索节点；新转存还需所选网盘的有效原生授权、独立点播目录及对应 OpenList 挂载。播放还需状态库、该盘的可用配置与匹配 owner（新盘），以及服务进程和播放器均可访问的 OpenList。空配置可正常启动 `/health`，但不代表依赖已就绪。
- `deploy/compose/docker-compose.yml` 已默认将搜索配置路径 `VOD_SEARCH_CONFIG` 设为 `/data/data/search.json`（位于可写持久卷内），可在 WebUI `#sources` 中直接编辑保存。如需预置参考示例，也可参照 [search.example.json](../examples/search.example.json)（占位节点默认为禁用状态）。

## Docker Compose 安装

在项目根目录创建私有环境文件，并在首次启动前设置管理员令牌。以下命令用随机 256 位令牌替换 `.env` 中的空 `VOD_ADMIN_TOKEN`；令牌不会打印到终端：

```sh
(
set -eu
umask 077
test -e .env || cp .env.example .env
chmod 600 .env
QUARK_VOD_ADMIN_TOKEN="$(openssl rand -hex 32)" python3 - <<'PY'
import os
from pathlib import Path
import tempfile

path = Path(".env")
lines = path.read_text(encoding="utf-8").splitlines()
key = "VOD_ADMIN_TOKEN="
matches = [line for line in lines if line.startswith(key)]
if len(matches) != 1:
    raise SystemExit(".env 中缺少 VOD_ADMIN_TOKEN 项")
if matches[0][len(key):].strip():
    raise SystemExit(".env 已有 VOD_ADMIN_TOKEN，未覆盖现有令牌")
lines = [key + os.environ["QUARK_VOD_ADMIN_TOKEN"] if line.startswith(key) else line for line in lines]
descriptor, temporary = tempfile.mkstemp(prefix=".env.", dir=".")
try:
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write("\n".join(lines) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
except BaseException:
    os.unlink(temporary)
    raise
PY
)
```

编辑 `.env`，至少按你的环境设置 `OPENLIST_API`、`OPENLIST_PUBLIC`、`PENDING_BASE_URL` 和 `OPENLIST_ADMIN_PASS`；使用夸克时再设置 `QUARK_COOKIE`，其他盘按下方接入章节配置。不要把 Cookie、密码或管理员令牌提交到版本库。`.env` 已被 Git 忽略；仍应保留 `chmod 600`。

三个地址的用途不同：

- `OPENLIST_API` 是 Quark-VOD 服务进程访问 OpenList API 的地址。独立容器可使用 `host.docker.internal`，只适用于 Docker 容器能够通过该名称访问宿主机服务的场景。
- `OPENLIST_PUBLIC` 在独立模式下须同时对点播进程和播放器可达。全家桶的内部读取开关见上文。
- `PENDING_BASE_URL` 是播放器访问 Quark-VOD `/play` 等路径时使用的基础地址。远端电视或手机不能使用指向自身的 `localhost`。

检查 Compose 配置并启动：

```sh
docker compose -f deploy/compose/docker-compose.yml config -q
docker compose -f deploy/compose/docker-compose.yml up -d --build
docker compose -f deploy/compose/docker-compose.yml ps
curl --fail --show-error http://127.0.0.1:8099/health
```

默认只将宿主机的 `127.0.0.1:8099` 发布到容器的 8099 端口。容器内部监听 `0.0.0.0` 不等于宿主机所有网络接口都已开放。Compose 将状态保存在持久卷中，容器根文件系统只读、以非 root 用户运行，内存限制为 256 MiB、进程数限制为 128。以下本机 curl 示例使用默认宿主机端口 8099；修改 `VOD_PORT` 后请相应调整。卷的真实名称可能带 Compose 项目前缀；不要假定它在 Docker 中的名字一定是裸 `quark_vod_data`。

打开 `http://127.0.0.1:8099/admin`，输入刚设置的管理员令牌。也可以在 Bash 中交互输入令牌，并用 API 检查鉴权：

```sh
read -rsp 'VOD_ADMIN_TOKEN: ' VOD_ADMIN_TOKEN; printf '\n'
curl --fail --show-error --silent \
  --config <(printf 'header = "Authorization: Bearer %s"\n' "$VOD_ADMIN_TOKEN") \
  http://127.0.0.1:8099/api/admin/plugins
unset VOD_ADMIN_TOKEN
```

`/health` 是公开的存活检查，不检查夸克 Cookie、OpenList、搜索源或播放能力。管理 API 继续接受兼容 Bearer 请求，WebUI 登录后通过 HttpOnly、SameSite=Strict Cookie 保持会话，30 天无管理操作后需重新输入令牌。Cookie 认证的有副作用请求须通过同源 Origin 校验。退出会清除当前浏览器的 Cookie，管理员令牌更换会使现有会话失效。`/docs` 和 `/openapi.json` 默认可公开读取。

## 让局域网设备播放

默认端口仅绑定宿主机回环地址，只有宿主机自身能连接。要让电视或手机从局域网连接，可在 `.env` 中将 `VOD_PUBLISH_ADDRESS` 设为宿主机的局域网 IP，并将 `PENDING_BASE_URL`、`OPENLIST_PUBLIC` 改成播放设备能访问的地址。例如宿主机 IP 为 `192.168.1.10` 时：

```dotenv
VOD_PUBLISH_ADDRESS=192.168.1.10
VOD_PORT=8099
PENDING_BASE_URL=http://192.168.1.10:8099
OPENLIST_PUBLIC=http://192.168.1.10:5244
```

请替换成自己的地址，并确认 OpenList 的端口同时对服务进程和播放设备可达。修改后执行 `docker compose -f deploy/compose/docker-compose.yml up -d` 使端口和环境变量生效。若通过反向代理或 VPN 提供访问，应确保服务进程和播放器都能访问配置的两个公共地址，并由网络边界限制访问范围。

播放接口 `/play`、`/pending`、`/media/{id}` 和 `/clean` 不要求管理员 Bearer；管理令牌不是媒体用户认证系统。不要把服务端口直接暴露到公网。远程访问应放在适合播放器的 TLS、VPN 或访问控制网关之后。

## 配置文件与凭据

Compose 的 `.env` 同时用于 Compose 插值和 `env_file` 注入容器；它不是应用自动发现的配置文件。Compose 固定容器内 `VOD_PORT=8099`、`VOD_BASE_DIR=/data` 和搜索配置 `/data/data/search.json`；`.env` 中的 `VOD_PORT` 只控制宿主机发布端口。

原生 Python 进程只有显式设置 `VOD_ENV_FILE=/绝对路径/文件` 才会读取环境文件。它不会自动搜索当前目录或 HOME 下的 `.env`。不要原样沿用 `.env.example` 的 Docker 地址：例如原生 Linux 通常不能解析 Compose 提供的 `host.docker.internal`，应改为 OpenList 的真实可达地址。进程环境中的普通配置值优先于指定环境文件中的值；显式设置为空字符串也会覆盖文件值。

常用设置如下，完整默认值及可选集成开关以 [`apps/server/src/quark_vod/infrastructure/config/config.py`](../apps/server/src/quark_vod/infrastructure/config/config.py) 为准：

| 设置 | 用途 |
|---|---|
| `VOD_BASE_DIR`、`VOD_DATA_DIR`、`VOD_LOG_DIR`、`VOD_STATE_DB` | 原生部署的数据、日志和 SQLite 状态位置；Compose 默认将状态置于 `/data` 卷 |
| `VOD_HOST`、`VOD_PORT` | 原生服务监听地址和端口；Compose 覆盖容器监听配置 |
| `VOD_ADMIN_TOKEN` | 管理 API 的 Bearer 令牌；不要留空后再开放管理 API |
| `VOD_SEARCH_CONFIG`、`VOD_SEARCH_PLUGINS` | 搜索 JSON 文件及显式允许的 Python provider entry point |
| `OPENLIST_API`、`OPENLIST_PUBLIC`、`OPENLIST_ADMIN_USER`、`OPENLIST_ADMIN_PASS` | OpenList 服务地址、播放器地址及访问凭据 |
| `QUARK_COOKIE`、`QUARK_MOUNT`、`QUARK_PLAY_MOUNT` | 夸克 Cookie 授权及写入、播放挂载路径 |
| `VOD_DRIVE_<盘ID>_*` | 四个新盘的启用、原生凭据及独立目录映射；详见多网盘接入 |
| `VOD_DRIVE_PLUGIN_DIR`、`VOD_DRIVE_PLUGIN_DIR_FILE` | 可选管理员本机驱动目录，文件来源的内容为目录绝对路径；默认 `BASE_DIR/drive-plugins` |
| `QUARK_SAVE_BACKEND`、`QUARK_OFFICIAL_ACCESS_TOKEN` | 可选官方 Skill/Open API 写入后端（`auto`、`legacy` 或 `official`）；OAuth token 与 Cookie 独立 |
| `PENDING_BASE_URL` | 播放器访问 Quark-VOD 的基础 URL |
| `VOD_JELLYFIN_ENABLED`、`JELLYFIN2_API_BASE`、`JELLYFIN2_KEY`、`JELLYFIN2_DB` | 可选 Jellyfin 集成；默认关闭 |
| `VOD_MAINTENANCE_ENABLED`、`VOD_STARTUP_SCAN`、`VOD_STARTUP_WRITE_PROBE`、`SELFHEAL_ENABLED` | 维护、启动扫描、启动写探测和后台自愈；默认关闭 |
| `AI_PARSE_ENABLED`、`AI_PARSE_BASE_URL`、`AI_PARSE_MODEL`、`OPENAI_API_KEY` | 可选 AI 弱名称辅助；默认关闭 |

支持对应 `_FILE` 文件来源的凭据有 `OPENLIST_ADMIN_USER`、`OPENLIST_ADMIN_PASS`、`VOD_ADMIN_TOKEN`、`JELLYFIN2_KEY`、`QUARK_COOKIE`、`QUARK_OFFICIAL_ACCESS_TOKEN`、`QUARK_OFFICIAL_REFRESH_TOKEN` 和 `OPENAI_API_KEY`。AI 解析 token 使用单独的 `AI_PARSE_TOKEN_FILE`。凭据文件应以只读方式挂载。若同一凭据的普通变量和 `_FILE` 同时存在，普通变量优先，即使它是空值；使用文件方式时，应从 `.env`/`env_file` 中移除该普通变量。`VOD_ADMIN_TOKEN_FILE` 仅设置路径还不够，必须同时挂载文件。

Compose 示例的 `QUARK_COOKIE`、`OPENLIST_ADMIN_PASS` 和 `VOD_ADMIN_TOKEN` 是空项。启用 `_FILE` 前移除相应空项，否则空值会覆盖文件。管理台修改的夸克 Cookie 会写入持久数据目录中的 `quark_cookie.txt`，并持续覆盖环境中的 Cookie，直到通过管理 API 清除该持久值。

官方 Skill 的 OAuth 授权可直接在 WebUI「配置与集成」页点击「开始官方授权」完成。服务端会把 access/refresh token 写入数据目录的 `runtime-settings.json`（`0600`），浏览器不会收到 token。也可以在受控部署中使用 `QUARK_OFFICIAL_ACCESS_TOKEN_FILE` 和 `QUARK_OFFICIAL_REFRESH_TOKEN_FILE` 提供环境凭据，并设置 `QUARK_SAVE_BACKEND=auto`（或显式使用 `official`）。Cookie 与 OAuth 独立：Cookie 用于分享读取和转存后核验，OAuth 用于官方 Open API 写入；单纯更换 Cookie 不会刷新 OAuth token。

Docker 可将管理员令牌单独放在宿主机文件中。Compose 会把文件以 bind mount
提供给固定的容器 UID/GID `10001:10001`；宿主机文件不能使用只有宿主用户可读的
`0600`，否则容器进程通常无法读取。下面用 `0700` 的父目录限制宿主机其他普通用户
访问，再让挂载文件可读；Docker 守护进程和容器内的服务进程仍能读取该文件：

```sh
install -d -m 700 "$HOME/.config/quark-vod"
token_path="$HOME/.config/quark-vod/admin-token"
token_tmp="$(mktemp "${token_path}.tmp.XXXXXX")"
trap 'rm -f "$token_tmp"' EXIT
openssl rand -hex 32 > "$token_tmp"
chmod 444 "$token_tmp"
mv -f "$token_tmp" "$token_path"
trap - EXIT
```

如果宿主机有更严格的 UID/GID 管理，也可以把文件属主/属组设为容器的
`10001:10001` 并使用 `0400` 或 `0440`；不要在未验证容器可读性的情况下直接使用
`0600`。宿主机的 Docker daemon/root 仍可能读取 bind mount，这是本地容器部署的信任边界。

在项目根目录创建 `compose.secrets.yml`，并将宿主机路径替换成实际路径：

```yaml
services:
  quark-vod:
    environment:
      VOD_ADMIN_TOKEN_FILE: /run/secrets/vod_admin_token
    volumes:
      - /home/USER/.config/quark-vod/admin-token:/run/secrets/vod_admin_token:ro
```

删除 `.env` 中的 `VOD_ADMIN_TOKEN=` 行，再用 `-f deploy/compose/docker-compose.yml -f compose.secrets.yml` 作为 Compose 文件参数运行后续的 `config`、`up`、`exec` 等命令。只设置容器路径但不挂载宿主机文件会导致管理认证不可用。

## 多网盘接入（默认关闭）

当前版本支持夸克、阿里云盘、115、天翼云盘、百度网盘的原生适配器。四个新盘默认全部关闭；仅挂载 OpenList、安装搜索插件或升级程序都不会自动启用。当前完成的是合成 fixture 与协议回归，尚未使用真实账号验收云端保存、完整播放和删除。

先在所选网盘创建独立的点播目录，再将同一账号、同一目录挂载到 OpenList。在 WebUI「配置与集成」的网盘设置中填写以下配置：

| 驱动 ID | 原生凭据与账号 | 点播目录与额外设置 |
| --- | --- | --- |
| `alipan` | 原生 `refresh_token`、真实 `account_id`；不能用开放平台 OAuth token 代替 | 已存在目录的 `root_id`、账号资源盘 `drive_id`；`device_id`、`app_id` 可选 |
| `p115` | 开放接口 `access_token`、分享网页 `cookie`；两套凭据必须属于同一 `account_id` | 已存在目录的 `root_id` |
| `cloud189` | 网页 `cookie`、真实用户 ID `account_id` | 已存在目录的 `root_id` |
| `baidu` | 网页 `cookie`、真实 uk `account_id` | `root_id` 是盘内已存在的绝对路径，例如 `/点播`，不是数字目录 ID |

各盘还需填写 `write_mount`、`write_root`、`play_mount`、`play_root`。默认挂载分别是 `/阿里云盘`、`/115网盘`、`/天翼云盘`、`/百度网盘`，默认点播路径为对应挂载下的 `/点播`。这些 OpenList 路径必须与原生目录真实对应；应用不会替用户创建挂载或猜测目录 ID。路径必须为规范绝对路径，点播路径属于对应挂载，启用盘的点播根与其他盘（含夸克）不得重叠或互相包含。

也可通过环境变量提供默认值，前缀分别为 `VOD_DRIVE_ALIPAN_`、`VOD_DRIVE_P115_`、`VOD_DRIVE_CLOUD189_`、`VOD_DRIVE_BAIDU_`。字段名转大写后接在前缀后，字符串字段均支持 `_FILE`；`ENABLED` 使用 `0/1`，不支持 `_FILE`。以下只展示阿里配置结构，值须替换为真实账号和已有目录：

```dotenv
VOD_DRIVE_ALIPAN_ENABLED=0
VOD_DRIVE_ALIPAN_ACCOUNT_ID=真实用户ID
VOD_DRIVE_ALIPAN_DRIVE_ID=真实资源盘ID
VOD_DRIVE_ALIPAN_ROOT_ID=已有点播目录ID
VOD_DRIVE_ALIPAN_WRITE_MOUNT=/阿里云盘
VOD_DRIVE_ALIPAN_WRITE_ROOT=/阿里云盘/点播
VOD_DRIVE_ALIPAN_PLAY_MOUNT=/阿里云盘
VOD_DRIVE_ALIPAN_PLAY_ROOT=/阿里云盘/点播
VOD_DRIVE_ALIPAN_REFRESH_TOKEN_FILE=/run/secrets/alipan_refresh_token
```

115 对应 `VOD_DRIVE_P115_ACCESS_TOKEN_FILE` 与 `VOD_DRIVE_P115_COOKIE_FILE`；天翼、百度分别对应 `VOD_DRIVE_CLOUD189_COOKIE_FILE`、`VOD_DRIVE_BAIDU_COOKIE_FILE`。容器内凭据路径必须实际只读挂载且对服务 UID 可读，普通变量与 `_FILE` 的优先级沿用上一节。

WebUI 保存的值写入 `DATA_DIR/drive-settings.json`（`0600`），同字段会覆盖环境默认值。秘密字段为空表示保留旧值，只有显式清除才删除；公开响应只说明凭据是否存在。阿里使用应用私密配置时会以旧值匹配方式保存轮换后的原生刷新令牌，不增加页面配置 revision；环境或只读 `_FILE` 来源不会被自动改写，续期后需同步维护来源，详见各盘说明。

管理 API 接受兼容的 Authorization Bearer [SECRET]，WebUI 登录后使用会话 Cookie。使用顺序为：

1. `GET /api/admin/drives` 读取本地配置、字段说明及 `revision`，不访问云盘。
2. `PUT /api/admin/drives/{drive_id}` 提交同一 `revision`、`enabled`、`values` 和可选 `clear_secrets`；成功后 revision 增加，冲突返回 409，须重读后核对，不能盲目覆盖。
3. 配置完备后显式启用，再调用 `POST /api/admin/drives/{drive_id}/test`；关闭的驱动不会执行检测。

PUT 请求结构如下；凭据字段同样放入 `values`，不应写入公开示例或源码：

```json
{
  "revision": 0,
  "enabled": false,
  "values": {
    "account_id": "真实用户ID",
    "root_id": "已有点播目录ID",
    "write_mount": "/阿里云盘",
    "write_root": "/阿里云盘/点播",
    "play_mount": "/阿里云盘",
    "play_root": "/阿里云盘/点播"
  },
  "clear_secrets": []
}
```

`/test` 只核验账号与已存在的点播目录，不保存或删除媒体；鉴权过程可能续期、建立阿里设备会话或原子轮换私密令牌。通过只读检测仍不能证明实际云写、配额、OpenList 字节读取或终端播放可用。原有夸克能力写探针见下方验收顺序。

PanSou 请求只携带当前启用且支持检查的网盘类型。全家桶侧车默认接受 `quark,aliyun,115,tianyi,baidu`，可通过 `PANSOU_CLOUD_TYPES` 覆盖；外部侧车或上游的过滤范围仍需单独核对，应用不会自动更改外部配置。阿里、115、天翼的上游类型名分别为 `aliyun`、`115`、`tianyi`。搜索只返回候选，实际保存统一进入公共 `TransferService`。

各盘的授权、接口和限制见[阿里](providers/alipan.md)、[115](providers/p115.md)、[天翼](providers/cloud189.md)、[百度](providers/baidu.md)。跨盘换源目前明确拒绝；已有任务的恢复、播放和删除按记录的 `pan_type` 与不可变 owner 选择账号和目录，不会改用当前默认盘。

### 可选驱动插件热插拔

管理员可在本机插件目录放置审阅后的 `manifest.json` 与 `adapter.py`，再到「配置与集成 → 网盘驱动」重新发现并显式加载。发现不执行代码，无 Web 上传或远程安装入口；插件是服务权限下的可信 Python，须按[驱动插件契约](drive-plugins.md)核对权限、接口版本与依赖。API/Worker 使用相同插件内容和共享运行状态。

内建五盘和外部驱动都受接单门禁保护：停止接单后等待在途网盘操作，空闲才可卸载；恢复接单可取消停用。busy 不统计物理播放器连接，不强杀在途操作。驱动 active 与账号 enabled 分别管理，加载不会自动启用四个默认关闭的账号。外部版本更新前先排空、卸载，旧任务绑定原实现摘要；恢复原任务需原安装包摘要、账号和目录仍一致。

卸载后的新 `/media` HEAD/Range 与带 `transfer_id/v` 的 VOD `/clean` 会重核验 owner 和代次；旧/独立 clean URL 仍使用原主机白名单。已打开的纯主机字节流可继续，外部 OpenList 直链不能撤回，因此停止接单或卸载不保证终止当前视频。

## 原生 Python 安装

在 Linux 上从项目源码根目录安装。创建原生专用配置，生成独立令牌文件并引用它；同时把 OpenList 地址改为本机或服务进程实际可达的地址：

```sh
(
set -eu
test -e .env.native || cp .env.example .env.native
chmod 600 .env.native
install -d -m 700 "$HOME/.config/quark-vod"
token_path="$HOME/.config/quark-vod/admin-token"
if test -e "$token_path"; then
  printf '令牌文件已存在，未覆盖：%s\n' "$token_path" >&2
  exit 1
fi
token_tmp="$(mktemp "${token_path}.tmp.XXXXXX")"
trap 'rm -f "$token_tmp"' EXIT
openssl rand -hex 32 > "$token_tmp"
chmod 600 "$token_tmp"
if ! ln "$token_tmp" "$token_path"; then
  printf '无法创建令牌文件，目标可能已存在：%s\n' "$token_path" >&2
  exit 1
fi
rm -f "$token_tmp"
trap - EXIT
sed -i '/^VOD_ADMIN_TOKEN=/d; /^VOD_ADMIN_TOKEN_FILE=/d' .env.native
printf 'VOD_ADMIN_TOKEN_FILE=%s\n' "$HOME/.config/quark-vod/admin-token" >> .env.native
python3 -m venv .venv
.venv/bin/python -m pip install ./apps/server
)
```

编辑 `.env.native`，设置实际服务地址；令牌文件路径已写入配置，不要再添加普通的 `VOD_ADMIN_TOKEN` 值。需要搜索时，再复制并配置 `examples/search.json`。然后运行：

```sh
VOD_ENV_FILE="$PWD/.env.native" \
VOD_SEARCH_CONFIG="$PWD/examples/search.json" \
  .venv/bin/quark-vod --host 127.0.0.1 --port 8099
```

原生默认仅绑定 `127.0.0.1`。如要让其他设备访问，必须显式选择可达的监听地址、配置对应的 `PENDING_BASE_URL` 和 `OPENLIST_PUBLIC`，并设置防火墙或受控访问层。单实例只使用一个进程和一个 worker；SQLite 状态、转存协调与缓存容量均按单进程设计。Python 包从本地源码安装，本文不假设有可直接 `pip install quark-vod` 的外部包索引。

## 搜索源配置

默认 Compose 将容器内搜索配置设为 `/data/data/search.json`（位于持久卷 `quark_vod_data` 内），通过 WebUI「搜索源（`#sources`）」即可直接保存并热加载；自定义 Compose 部署若需从宿主机挂载文件，建议挂载整个目录而不是单个文件，以免宿主原子替换文件（更换 inode）后容器内仍读到旧 inode。节点字段与错误语义见[搜索插件文档](plugins.md)。

## Jellyfin 与独立播放模式

关闭 Jellyfin 时，成功解析后直接返回已验证的播放 URL，不创建 STRM 文件。搜索使用已启用的搜索源，并过滤尚未启用的网盘候选；新转存需要所属网盘授权及对应 OpenList。已有记录播放还会按 `pan_type` 核对该盘配置，新盘另核对持久 owner，然后使用服务进程和播放器均可访问的 OpenList。

启用 Jellyfin 是可选集成。请求的影片或剧集必须已有稳定 STRM 映射；缺失映射是集成配置问题，不代表所属网盘云端没有资源。Jellyfin 的密钥、库路径和保护数据库必须按本机部署单独配置。启用维护或删除操作前，先阅读[架构说明](architecture.md)和对应集成契约。

## 升级、备份与回滚

### 从旧的宿主耦合部署迁移

3.0.0 将公共 Compose 与宿主集成分开。旧部署可能使用 host 网络、宿主目录和源码挂载；新版公共 Compose 使用独立的数据卷，默认只发布回环端口。直接替换 Compose 后启动，可能得到一个全新的空状态库；这不表示旧数据已经迁移。数据库 schema 兼容不等于部署配置兼容。

替换旧 checkout 前，保留旧 Compose、覆盖文件、项目名和实际挂载信息。使用旧镜像及旧 Compose 完成下方备份流程，把 `state_db` 改为旧容器实际使用的状态库路径。确认已备份状态库、STRM/NFO、凭据和搜索配置后，再选择继续使用宿主适配，或将已校验的快照迁入独立部署。

沿用旧数据时，通过自己的 Compose 覆盖文件显式保留数据挂载和容器内路径，并设置 `VOD_STATE_DB`、`VOD_CINEMA2_DIR` 及所需集成。`strm_map` 中的既有路径必须仍能从新容器访问；只复制 SQLite 文件不能完成媒体库迁移。核对非 root 用户对各持久目录的访问权限，不要通过递归修改整个媒体库属主来解决权限错误。保留旧部署和备份，验收后再决定是否移除。

新版本只在显式指定 `VOD_ENV_FILE` 时读取环境文件；搜索源、OpenList 凭据来源和可选集成也必须明确配置。Jellyfin、AI、自愈和破坏性维护默认关闭，不能依赖旧版的隐式 HOME 路径、站点或开关。

### 备份与回滚流程

升级前安排维护窗口，确认没有正在进行的远端保存或播放，再暂停入口和共用状态库的宿主作业。停止所有旧版服务进程、容器和其他写者，并确认它们已退出后才启动新版；升级不支持新旧版本重叠运行。SQLite 启动锁只串行化迁移过程，不能阻止旧进程在迁移完成后继续写。最近记录只能辅助判断。保留旧版 Compose 文件、项目名和启动参数、`.env`、私有搜索配置、凭据文件及集成部署的 STRM/NFO；备份应限制访问。

以下 Bash 示例在旧版项目目录执行。若部署使用自定义项目名、环境文件或覆盖文件，请将这些参数加入 `compose` 数组。自定义数据目录时，先确认实际数据卷及容器内状态库路径，再调整 `state_db`。脚本错误即停止，服务可能已停止；备份未经校验不能继续升级。

```bash
(
set -euo pipefail
umask 077
compose=(docker compose -f deploy/compose/docker-compose.yml)
state_db=/data/data/quark_plays.db
container=$("${compose[@]}" ps --all --quiet quark-vod)
[[ -n "$container" && "$container" != *$'\n'* ]] || {
  echo '预期 quark-vod 恰好对应一个容器，已停止操作。' >&2
  exit 1
}
image_id=$(docker inspect --type container --format '{{.Image}}' "$container")
backup_dir=$(mktemp -d "$PWD/quark-vod-backup.XXXXXXXX")
printf '备份目录：%s\n' "$backup_dir"
rollback_image="quark-vod:rollback-${backup_dir##*.}"
docker image tag "$image_id" "$rollback_image"
docker image save -o "$backup_dir/image.tar" "$rollback_image"
printf 'services:\n  quark-vod:\n    image: %s\n' "$rollback_image" > "$backup_dir/rollback.yml"

"${compose[@]}" stop quark-vod
temporary=$(mktemp "$backup_dir/.state.XXXXXXXX")
trap 'rm -f -- "$temporary"' EXIT
"${compose[@]}" -f "$backup_dir/rollback.yml" run --rm --no-deps -T \
  --pull never --entrypoint python quark-vod - "$state_db" > "$temporary" <<'PY'
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

with tempfile.TemporaryDirectory() as directory:
    copy = Path(directory) / "state.db"
    with closing(sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(copy)) as destination:
            source.backup(destination)
            if destination.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise SystemExit("无法生成独立的 SQLite 快照")
    with copy.open("rb") as stream:
        shutil.copyfileobj(stream, sys.stdout.buffer)
PY
test -s "$temporary"
python3 - "$temporary" <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

with closing(sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True)) as db:
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise SystemExit("SQLite 备份校验失败")
    print("备份校验通过，schema =", db.execute("PRAGMA user_version").fetchone()[0])
PY
ln -- "$temporary" "$backup_dir/state.db"
)
```

SQLite backup API 将已提交的 WAL 内容纳入快照。备份容器在临时目录生成快照；数据库若接近 Compose 的 `/tmp` 容量上限，须为备份命令提供容量足够的专用临时空间。成功后保留完整备份目录，其中有旧镜像、回滚覆盖文件和通过校验的状态库。

4.0.0 使用 schema 4。`state_schema.py` 在同一写事务中将可识别的 schema 0、1、2、3 逐级升级到 4。先做 `quick_check`，再迁移并核对表、字段、约束、索引和触发器。失败回滚并停止启动。迁移 4 提取日历状态并约束活动清理队列，冲突路径须先人工核实。3.7.0 会拒绝 schema 4。回到旧版本需要经过校验的旧库快照和匹配的运行配置，具体步骤见[迁移与恢复](unified-migration.md)。

换成新版源码和匹配配置后，沿用同一 Compose 项目名和原数据卷。使用同样的项目参数及需要的覆盖文件，依次执行：

```sh
docker compose -f deploy/compose/docker-compose.yml config -q
docker compose -f deploy/compose/docker-compose.yml build quark-vod
docker compose -f deploy/compose/docker-compose.yml up -d --no-build --pull never --force-recreate quark-vod
```

核对 `/health` 返回的版本并完成下方验收，再恢复定时任务和入口。只有确认旧程序兼容当前状态库与配置时，才能只回滚镜像。停掉服务和共享写者后，切回旧版配置，确认项目名、卷和路径正确。在其他覆盖文件之后追加备份目录的 `rollback.yml`，独立选用旧镜像。默认 Compose 示例：

```sh
backup_dir=/absolute/path/to/quark-vod-backup.XXXXXXXX
docker image load -i "$backup_dir/image.tar" &&
  docker compose -f deploy/compose/docker-compose.yml -f "$backup_dir/rollback.yml" config -q &&
  docker compose -f deploy/compose/docker-compose.yml -f "$backup_dir/rollback.yml" \
    up -d --no-build --pull never --force-recreate quark-vod
```

状态库不兼容时，先停掉全部写者并关闭其他数据库连接。保留升级后的配置和状态库，把主库及存在的 `-wal`、`-shm`、`-journal` 一起移离原路径。只有接受备份后新增的状态记录丢失时，才把校验过的 `state.db` 恢复到原路径，保持卷内属主和权限。恢复的主库不能与之前的 WAL/SHM 混用。再次验证完整性后，用与备份匹配的镜像和配置启动。升级与回滚均应保留数据卷。

### 多网盘完整恢复集

上面的脚本仅保留镜像与 SQLite 快照，**不是完整的多网盘恢复备份**。在停止 API、独立 Worker 和其他共享写者后，还须同步保留：

- 同一时点的管理初始化及撤销文件、运行设置、通知与限频、选片与目录身份、季偏好、任务队列、参数、预检、规则及写入意图。同步保留 `replacement_intents/`、`subtitle_intents/` 和相关收据。缺少其中的未决记录可能使恢复失去判断依据。
- 共享卷须支持 POSIX 文件锁、同目录硬链接、原子替换和文件及目录同步。私密文件须由服务运行用户持有，单链接、`0600`，路径各级不得使用符号链接。恢复前先确认合法来源与归属，禁止对未知目录批量放宽权限或删除日志。详见[私密文件与故障恢复](architecture.md#私密文件与故障恢复)。

- `DATA_DIR/drive-settings.json`（`0600`）、已有私密运行配置与所有外部 `*_FILE` 来源。
- `DATA_DIR/drive-owners/` **整个目录树**及原属主、权限；其中每个任务 owner 文件为 `0600`，属于恢复和删除的业务权威，不能按缓存清理。
- `DATA_DIR/drive-runtime/` **完整树**，其中 `plugins.json` 为 `0600`，保存驱动接单状态和 generation；不要删除状态使已停止的驱动恢复默认接单。
- 已登记插件的原 `manifest.json` 与 `adapter.py`，以及插件目录配置；外部 owner 绑定实现摘要，安装新版本不能自动接管旧任务。
- API 和 Worker 实际解析后的 `DATA_DIR`、`VOD_STATE_DB` 绝对路径，以及原生账号、目录和 OpenList 读写挂载的对应清单；清单也应限制访问。

owner 存放于 `drive-owners/<状态库路径指纹>/<transfer-id>.json`，路径指纹为 `sha256(os.path.abspath(STATE_DB).encode()).hexdigest()[:24]`。它取决于进程所见的状态库绝对路径：即使 SQLite 字节未变，跨机器或容器后改了 `VOD_STATE_DB` 路径，也会切换 owner 命名空间。API 与 Worker 必须共享同一份配置、owner 树与相同的状态库绝对路径。

跨路径恢复须停掉所有写者，先核对数据库任务 ID、真实账号、原生目录及 OpenList 映射，再显式迁移并核验 owner 路径对应关系；当前没有自动迁移命令。缺失或不匹配的 owner 会阻止已有新盘任务继续读取、恢复或清理，不能删除 owner 或重建空 owner 来“解锁”。详细流程见[迁移指南](unified-migration.md)。

回滚代码必须保留当前数据库、私密配置、owner 与 drive-runtime 整树及原插件安装包；必须确认目标程序理解当前 schema 和所有在用驱动。回滚版本应支持这些驱动，或能明确拒绝新盘记录，不能将其解释为夸克。

## 网页通知配置

管理台的“通知”页可配置 Telegram，保存后立即生效，再显式发送测试消息。Bot token 不回显，留空保留已有密钥；用户无需修改环境文件。详见[通知设置](notification-settings.md)。通知配置与机器人接收心愿单独立。

## 验收顺序

按层验证，不要把单个健康检查当成可播证明：

1. `/health` 返回成功：仅证明 HTTP 服务进程可响应。
2. `/api/admin/plugins` 可用：证明管理员令牌配置和认证有效；搜索状态仍需确认已配置并启用预期节点。
3. 四个新盘先用 `GET /api/admin/drives` 核对配置，再显式执行 `POST /api/admin/drives/{drive_id}/test`：这是账号与目录的业务只读核验，鉴权可能续期、注册设备会话或更新私密令牌，不保存或删除媒体。
4. 原有夸克 `POST /api/admin/capability/probe` 会联系夸克和 OpenList，并可能执行唯一测试写入/删除；它与新盘只读检测不同，仅在已理解副作用并准备好时触发。
5. 每个准备启用的盘分别用允许的单个作品验证搜索、精确文件保存、OpenList 字节读取及播放器起播与 seek。保存完成、字节读取成功和终端播放是不同验收结果。本分支的合成 fixture 不代替这些真实账号验收。

搜索节点配置和热重载语义见[搜索插件文档](plugins.md)。安全边界见[安全说明](../SECURITY.md)。


### 显式元数据图片目录映射

孤立图片清理默认禁用。必须同时显式配置容器/执行进程可见的本地库目录 `JELLYFIN_METADATA_LIBRARY_DIR` 以及 Jellyfin 数据库中的路径前缀 `JELLYFIN_METADATA_LIBRARY_PREFIX`（默认均为空）。启用前请核对当前数据库路径、容器挂载、访问权限以及一次完整的媒体库扫描已完成；配置值本身不授予文件系统访问权限。

如有其它本地图片命名空间，必须通过 `JELLYFIN_METADATA_EXTERNAL_ROOTS` 显式声明（默认 `[]`），例如：

    JELLYFIN_METADATA_EXTERNAL_ROOTS=[{"prefix":"/metadata/actors","root":"/srv/images/actors"}]

该 JSON 数组仅允许 `prefix` 与 `root` 字段，最多允许 32 组映射且不超过 32 KiB；必须为规范化绝对路径且不含上级目录跳转（`..`）。所有前缀与解析后的真实根目录之间必须两两不相交（含主库映射本身），重复字段、重叠映射或未知命名空间均会被拒绝。系统不会暗自推断或内置任何特定宿主的 People/Studio 路径。

只有当解析所有已存在父目录与符号链接后证明目标严格位于已声明的外部根内且位于媒体库之外时，外部引用才会被安全排除；已存在的目标对象必须是普通文件。在已证明的合法外部边界内缺失图片不会影响主库完整性检查；权限失败、未映射命名空间及逃逸出外部根的悬空符号链接一律 Fail-Closed 报错终止。

## 可选统一影院与后台任务 Worker

同源管理台同时提供「影视」与「任务与模型」功能：
- TMDB API Key 与可选 Jellyfin 集成可直接在 WebUI「配置与集成（`#configuration`）」填写并保存，也可通过环境变量提供。
- 定时计划、各项任务及 AI 解析默认全部关闭；模型 ID 与调度表由页面管理保存（修订版 CAS），API 密钥保留在环境或只读凭据文件中。
- 原生安装可另行启动使用同一安装版本、数据目录与环境文件的独立进程：`quark-vod jobs --env /path/to/private.env worker --execute`。
- Docker 用户可通过 `--profile automation` 启用 `quark-vod-worker` 服务（例如 `docker compose -f deploy/compose/docker-compose.yml --profile automation up -d` 或 `docker compose -f deploy/compose/compose.all-in-one.yml --profile automation up -d`）。切勿对同一媒体库同时保留旧 cron 重复调度。迁移现有宿主时请先阅读[自动化说明](automation.md)与[迁移指南](unified-migration.md)。

驱动运行状态的恢复还须保留 `DATA_DIR/.drive-runtime-initialized` 私密初始化标记。已初始化后若 `drive-runtime/plugins.json` 或运行目录缺失，服务停止接单；不要删除标记来恢复默认状态。参见 `docs/drive-plugins.md`。

运行锁身份保护使用独立的 drive-runtime schema 2（SQLite 主库为 schema 4）。普通复制恢复或旧 schema 1 状态须在全部 API/Worker/旧写者停止后，先用 `quark-vod drives rebind-locks` 只读预检，再以冻结摘要、`--apply --writers-stopped` 显式重绑锁并轮换全部运行代次；保留驱动状态、账号和 owner。不得删标记或在线重建锁。完整步骤见[驱动离线恢复](drive-plugins.md#离线重建锁绑定)。
