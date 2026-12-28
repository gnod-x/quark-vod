# Quark-VOD Server

Python 3.11+ 服务端。此目录是独立 Python 分发根，不需要 Node、Android 或 Rust 才能安装。

在本目录执行 `python -m pip install -e '.[test]'`，通过 `quark-vod --help` 查看命令。直接启动可使用 `quark-vod serve` 或 `python -m quark_vod serve`。自管 ASGI 使用 `uvicorn quark_vod.main:create_app --factory --lifespan on --no-access-log`，保持单 worker。部署时请显式指定原有数据目录，避免因工作目录变化打开不同的数据库。

每次工厂调用返回独立的应用。生命周期启动时才分配播放客户端、任务池和媒体缓存。测试使用 `with TestClient(create_app()) as client`，请求从依赖取得所属应用的资源。退出等待已接收的保存任务和子任务结束。追更任务单独创建和关闭自己的播放实例。多实例仍共享进程配置和显式指定的数据目录。

- `src/quark_vod/api/`：管理、设备、会话和媒体路由。
- `application/`：片库、影院、点播与自动化用例。
- `domain/`：作品身份、转存状态、分享与播放结果。
- `engine/`：当前 Python 业务实现。规则移交给 Rust 后，对应模块只保留绑定调用。
- `infrastructure/`：数据库、配置、凭据、缓存、日志和 HTTP。
- `integrations/` 与 `workers/`：外部系统与后台任务。

管理台静态文件随包分发。仓库中的集成和跨语言检查由根目录 Makefile 负责。
