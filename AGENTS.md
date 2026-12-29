# Quark-VOD · 开发指引

当前执行点播的是 Python 服务端；Web 管理台由服务端托管。客户端 SDK 与 Rust 的契约测试不代表设备端已经实现点播。

Android TV 首发目标是电视端独立运行，不依赖 Python 服务端。“独立”指不要求部署 Quark-VOD Python 服务；网盘、片目和元数据等外部服务仍可能需要网络与各自授权。按[独立电视主线](docs/roadmap/cross-platform.md)推进 TV0、P0a/P0b、P1、P3/P4；TV1/TV2 远程设备 API 是可选路线，不作为默认前置。Python 仍是当前生产执行端，Rust 执行能力尚未实现；不得把目标描述成现状。

## 先按任务选入口

从改动涉及的模块开始。只查相关章节和调用方，跨模块变更再补读另一侧。表中的路径相对仓库根目录。

| 改什么 | 从哪里开始 |
| --- | --- |
| Android TV 客户端 | [电视端指引](apps/tv/AGENTS.md) · [独立电视主线](docs/roadmap/cross-platform.md) |
| Web 管理台或影院 | [前端指引](apps/admin/AGENTS.md) |
| API、网盘、转存、播放、后台任务 | [服务端指引](apps/server/AGENTS.md) |
| Rust 核心与绑定 | [Rust 指引](core/AGENTS.md) |
| SDK、播放器、跨语言协议 | [SDK](packages/sdk/README.md) · [公共契约](contracts/README.md)；从根目录运行 `make client-typecheck client-test`，跨端变更另验 `make architecture-test PYTHON=python` |
| 部署、升级或发布 | [安装指南](docs/quickstart.md) · [发布与交付](CONTRIBUTING.md#发布与交付) |
| 文档和规划 | [文档导航](docs/README.md) · [维护规则](CONTRIBUTING.md#文档维护) |

## 共同约束

- 现状看源码、公共契约和可复现的测试；发现冲突时说明差异。路线图是目标，归档和发行记录只证明当时情况。
- 复用现有业务实现。涉及接口变更时检查生产方、消费方和共享样例，不能把模拟结果写成已上线能力。
- 回归使用临时状态、合成凭据与媒体。不把真实账号、访问地址中的秘密或业务数据放入日志、样例或仓库。
- 根据任务范围验证，说明实际运行结果、跳过项和未验证项。提交、推送、发布、生产切换与调度变更以当次授权为准。
- 现行规则在对应主题更新一次即可。不要把每轮开发总结追加到本文件，也不要默认加载历史审计和部署记录。
