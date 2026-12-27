# Rust 共享核心

[Cargo 工作区](Cargo.toml)按最终模块划分。当前仅验证模型的跨语言一致性，**未替换 Python 的执行路径**。服务端运行和 SDK 只读浏览都不需要安装 Rust。

| 模块 | 职责与状态 |
| --- | --- |
| [vod-models](crates/vod-models/src/v1.rs) | 已定义 v1 点播意图，测试共享样例和 JSON Schema |
| [vod-engine](crates/vod-engine/src/lib.rs) | 宿主入口，目前只导出共享模型 |
| [vod-search](crates/vod-search/src/lib.rs) | 预留搜索与候选合并 |
| [vod-quality](crates/vod-quality/src/lib.rs) | 预留规格解析、证据与排序 |
| [vod-matcher](crates/vod-matcher/src/lib.rs) | 预留作品、年份、季集身份判断 |
| [vod-drive](crates/vod-drive/src/lib.rs) | 预留网盘协议与驱动 |
| [vod-transfer](crates/vod-transfer/src/lib.rs) | 预留转存与恢复状态机 |
| [vod-playback](crates/vod-playback/src/lib.rs) | 预留精确播放目标、媒体修订和会话 |
| [vod-storage](crates/vod-storage/src/lib.rs) | 预留持久化接口和事务边界 |

[Python 绑定](bindings/python/)与 [Android 绑定](bindings/android/)是宿主接入位置，不是独立业务实现。平台工具链和 FFI 依赖只在实际接入时添加。

根目录运行 `make core-test`，或在此运行 `cargo test --workspace --locked`。模型测试使用仓库中的[公共契约](../contracts/)，不访问网盘。
