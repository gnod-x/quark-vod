# 本地补丁：永久退役旧 Jellyfin / cinema

本说明仅适用于 `3.3.0a1+nolegacy.20261127` 本地发行。公共上游基线为同日蓝色 UI 发行；本地补丁没有重新构建或替换 UI。

## 行为约定

- 旧传统媒体库 `sync_all`、`auto_sync` 以及旧 AI 校准回写路径已永久退役。保留的兼容入口会在读取凭据、扫描目录或发起网络请求之前明确拒绝执行；设置 `VOD_HOST_TRADITIONAL_ENABLED=1` 也不能重新开启。
- 人物、跳过片头等保留的 Jellyfin 集成只针对当前 `jellyfin2` / `cinema2`。跳过管理 CLI 的 `--server` 只接受 `jellyfin2`，并验证目标为当前配置端点；原有写入开关与路径约束仍生效。
- 字幕批量清理函数必须显式传入绝对目录，不再默认扫描旧 `cinema` 或当前媒体库。CLI 必须传入字幕文件或明确目录；无参数直接退出。调用方仍需自行选择安全目标和 dry-run / AI 设置。
- TMDB 不再回退读取旧 Jellyfin 插件目录。使用显式配置的 TMDB 凭据或 `VOD_HOST_TMDB_XML` 指定的 XML。
- 当前 Jellyfin2 的观看历史、媒体、共享资源、现有自动化设置和受保护环境文件不属于删除范围。公网域名和隧道路由本次未处理。

## 可复现性

以蓝 UI 的 `public-source` 为基线，仅叠加 `verification/changed-files.json` 的 12 个文件，再更新包 `__version__`。12 个候选 SHA 和适用的基线 SHA 已核验；应用源码实际变化共 13 个文件。此次补充的文档与应用包隔离，不进入既有 wheel。

7 个 UI 静态文件逐字节不变。wheel、API、新 worker 安装的应用文件集合与 SHA 完全一致：92 个应用文件，其中 82 个 Python 文件。worker 依赖版本不升级。

本说明是发行后的本地补丁说明，未修改旧固定发行源。源码树中原始 `PKG-INFO` 只保留基线来源信息；已安装包版本以 wheel `METADATA` 和应用 `__version__` 为准。

部署记录、测试分组、证据位置及精确回滚流程见本发行根目录的 [RELEASE.md](../../RELEASE.md)。不要用旧源码整包覆盖本发行，也不要通过代码回滚恢复旧媒体库数据或凭据。
