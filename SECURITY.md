# 安全边界

Quark-VOD 是单进程点播服务，可按需接入夸克网盘、OpenList、Jellyfin 与搜索源。服务面向受信任的家庭内网、防火墙/VPN 之后或带认证的反向代理网关运行。管理员令牌用于保护运维管理接口，不构成多用户播放认证体系。

## 认证范围与首次初始化

管理员 Bearer 令牌可通过环境变量 `VOD_ADMIN_TOKEN`、`VOD_ADMIN_TOKEN_FILE`，或在首次启动后通过 WebUI 引导初始化（以 `0600` 权限持久化到 `DATA_DIR/admin-token`）。它保护全部 `/api/admin/*` 接口以及以下核心接口：

- `/stats`
- `/capability`
- `/preheat`

当服务端尚未配置任何管理员令牌时：

- 受保护的管理与统计接口返回 `503`（`admin_not_configured`）。
- 仅 `GET /api/setup/status` 与 `POST /api/setup/admin-token` 开放一次初始化设置：令牌须为 16 至 256 个非空白、非控制字符；持久化成功后或通过环境变量已存在令牌时，任何后续初始化请求均永久返回 `409`（`admin_already_configured`）。
- 令牌缺失、格式错误或不匹配时返回 `401`，在路由处理函数执行前即拦截。

以下内置路由按设计无需 Bearer 令牌即可访问：

- `/health`、`/`、`/admin` 与 `/admin-assets/*`
- `/api/setup/status` 与 `/api/setup/admin-token`（仅未配置管理员令牌时允许写入一次）
- `/docs`、`/redoc`、`/openapi.json` 与 `/docs/oauth2-redirect`
- `/play`、`/pending`、`/media/{transfer_id}` 与 `/clean`

接口文档与 schema 路由仅暴露接口定义，不会绕过管理鉴权；`/admin` 页面本身为静态外壳，所有管理动作均需浏览器内存中的 Bearer 令牌。播放路由会向能访问监听端口的客户端提供已转存媒体，且 `/play` 可能触发已配置的搜源与转存流程；`/media/{transfer_id}` 中的 `v` 参数用于标识片源版本，不是访问凭据。请勿将监听端口直接暴露到公网，跨不可信网络访问时请配合防火墙、VPN、TLS 及反代访问控制。

## 签名链接与访问日志

`/clean` 会通过查询参数接收上游 OpenList 下载地址（其中可能包含短期签名）。默认 `quark-vod` 与兼容入口已关闭 Uvicorn 访问日志，流清理日志也不会打印来源或生成后的 URL。但前端反向代理、容器运行时、自定义 Uvicorn 启动方式或链路追踪中间件仍可能记录完整请求路径。请将访问日志视为敏感信息，对 `/clean` 禁用或脱敏查询参数，并控制日志读取权限与保留周期。

切勿将夸克 Cookie、OpenList 密码、Jellyfin 密钥、TMDB 密钥、管理员令牌、带签名媒体 URL 或数据库转存暴露至源码库、Issue、截图或测试样本。WebUI 仅将管理员令牌保留在页面内存，不写入浏览器存储或 Cookie。

## `/clean` 流式清理代理边界

`/clean` 是受限的媒体流清理代理，而非通用 HTTP 抓取器：

- 首次请求的目标 Origin 必须匹配已配置的 `OPENLIST_PUBLIC` 或 `OPENLIST_API`，且路径位于 `/d/` 下载前缀下；拒绝 `.` / `..` 路径遍历、编码穿越、内嵌凭据或 fragment。可信管理员配置的 OpenList Origin 允许位于内网地址。
- 来自已配置 Origin 的重定向仍受 `/d/` 下载路径限制；跳转到第三方外部域名时，要求全部 DNS 解析结果均为公网可路由地址（拒绝私网/回环/保留网段），连接会固定已校验 IP，保持原始 TLS 域名校验，并禁用环境变量代理，防止 DNS 重绑定或 SSRF。
- 仅转发必要的 `User-Agent` 与 `Accept` 请求头，绝不向外部跳转或上游转发调用方的 `Cookie` 或 `Authorization`。
- 逐次仅处理单个字节区间（Range），以不超过 128 KiB 的流式分块读取，不将整部影片缓存在内存中。请结合网络与带宽限制保护播放端口。

## 搜索提供方与可选集成

JSON 搜索配置指定已安装提供方及其 HTTP 端点。允许可信管理员配置本地或内网盘搜服务地址（如 Compose 内的 PanSou 容器）；仅应允许可信管理员修改搜索配置并定期审阅节点地址。

通过 `VOD_SEARCH_PLUGINS` 显式允许的 `quark_vod.search` Python entry point 会在服务进程内执行，不属于沙箱隔离代码（可访问进程文件系统、网络与凭据），请只安装来源可信的扩展包。修改 JSON 节点支持热重载，安装或更新 Python 插件代码需要重启进程。

默认独立安装模式不启用 Jellyfin 集成、AI 名称辅助、启动写探测、后台自愈与破坏性清理维护。

## 维护与云盘删除保护

所有破坏性维护均需显式启用开关并接入 Jellyfin 保护核验：

- 所有维护变更均获取共享互斥锁，若必需的播放保护或远端枚举检查缺失、不可读、结构异常或不完整，立即按 Fail-Closed 原则终止。
- 实际修改或删除前，按具体任务核查 Jellyfin 播放会话、收藏状态、未完播进度、显式置顶、近期访问 grace 期以及元数据引用。
- OpenList 删除行为由远端驱动语义决定，Quark-VOD 不假定删除对象必然进入回收站或可恢复。
- 配额清理按 `playback_access`（回退至历史 `plays`）执行 LRU 淘汰：无访问记录优先淘汰，同时间较大目录优先。

## 私密状态与凭据保存

优先通过私密环境文件、`*_FILE` 只读凭据挂载或在认证后的 WebUI 中保存配置：

- 切勿将凭据文件纳入版本控制，并限制宿主访问权限；同一变量同时存在普通变量与 `*_FILE` 时普通变量优先，请勿混用造成歧义。
- 通过 WebUI 保存的私密文件（`DATA_DIR/admin-token`、`DATA_DIR/quark_cookie.txt`、`DATA_DIR/runtime-settings.json`、`DATA_DIR/notification-settings.json`）均通过目录文件描述符防符号链接遍历（`O_NOFOLLOW`）、互斥文件锁、`0600` 权限与 `os.replace` + `fsync` 原子写入，只写接口绝不在公开响应中回显秘密值。

## 漏洞报告

如发现疑似安全漏洞，请通过仓库维护者私密联系方式或 GitHub Private Vulnerability Reporting 渠道私下反馈。切勿在公开 Issue 中披露漏洞复现详情、Cookie、密码、私有分享链接、签名媒体地址或数据库副本。
