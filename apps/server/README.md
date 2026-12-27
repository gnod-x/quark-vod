# Quark-VOD Server

Python 3.11+ 服务端。此目录是独立 Python 分发根，不需要 Node、Android 或 Rust 才能安装。

在本目录执行 `python -m pip install -e '.[test]'`，通过 `quark-vod --help` 查看命令。ASGI 工厂为 `quark_vod.api:create_app`。部署时请显式指定原有数据目录，避免因工作目录变化打开不同的数据库。

- `src/quark_vod/api/`：管理、设备、会话和媒体路由。
- `application/`：片库、影院、点播、自动化和设备用例。
- `engine/`：当前 Python 业务实现。规则移交给 Rust 后，对应模块只保留绑定调用。
- `infrastructure/`：数据库、配置、凭据、缓存、日志和 HTTP。
- `integrations/` 与 `workers/`：外部系统与后台任务。

管理台静态文件随包分发。仓库中的集成和跨语言检查由根目录 Makefile 负责。
