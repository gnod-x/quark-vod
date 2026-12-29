# Python 服务端

Python 仍是当前生产点播执行端，但 Android TV 首发目标是不依赖 Python 服务端的独立运行。服务端改动继续保证现有 Web/worker/API 正常；电视本地引擎迁移按[独立电视主线](../../docs/roadmap/cross-platform.md)逐模块对照，不把远程 API 当成独立版默认实现。

从 [服务端入口](README.md) 定位代码。下表是任务索引，不是通读清单。命令在仓库根目录、已安装测试依赖的环境中执行。

| 任务 | 现行依据 | 针对性回归（位于 tests/） |
| --- | --- | --- |
| 作品身份、选片 | [身份与精确选择](../../docs/domains/source-identity.md) · [分享画像](../../docs/domains/share-profile.md) | `test_source_selection.py`、`test_source_selection_consistency.py` |
| 搜索与召回 | [搜索插件](../../docs/domains/plugins.md) · [召回](../../docs/domains/search-recall.md) | `test_search_recall_ticket_b.py`、`test_spider_registry.py` |
| 网盘与热插拔 | [会话与账号](../../docs/domains/multi-drive.md) · [插件](../../docs/drive-plugins.md) | `test_drive_architecture.py`、`test_drive_hotplug.py`、`test_drive_admin_api.py` |
| 转存、换源、恢复 | [账本](../../docs/architecture/storage.md#转存账本) · [恢复](../../docs/domains/transfer-recovery.md) | `test_transfer_architecture.py`、`test_transfer_ledger.py`、`test_source_replacement.py`、`test_transfer_recovery.py` |
| 播放、缓存、字幕 | [播放生命周期](../../docs/architecture/playback.md) | `test_playback_architecture.py`、`test_playback_lifecycle.py`、`test_drive_hotplug_playback.py` |
| 私密文件、配置 | [故障恢复](../../docs/architecture/storage.md#私密文件与故障恢复) · [运行设置](../../docs/architecture/runtime.md) | `test_private_architecture.py`、`test_private_state.py` |
| 影院、追更、清理 | [影院](../../docs/domains/unified-cinema.md) · [自动化](../../docs/domains/automation.md) | `test_daily_resume.py`、`test_continuous_round2.py`、`test_continuous_round4.py` |

- 领域层不调用基础设施。私密状态使用 [private.py](src/quark_vod/infrastructure/storage/private.py)；读取失败不是空状态。
- 身份核验先于画质排序。云写结果未知时只核对原任务和目标，不盲目重发。删除前核对归属、保护、共享引用与对象身份。
- 转存、换源收据和清理队列的运行时写入走 [TransferLedger](src/quark_vod/infrastructure/database/transfer_ledger.py)，事务内不联网。
- 播放资源归应用生命周期或本轮追更所有。复用共享任务队列，不从 API 隐式启动自动化 worker。
- 按文件独立执行，例如 `python -BI apps/server/tests/test_transfer_ledger.py`。完整离线回归用 `make test PYTHON=python`。包和容器另见[贡献指南](../../CONTRIBUTING.md#包ci-与版本)。
