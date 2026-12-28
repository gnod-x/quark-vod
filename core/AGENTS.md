# Rust 共享核心

- 先在[模块清单](README.md)区分已有模型、预留模块和绑定。不要把规划中的接口当作 Python 已使用的执行路径。
- 协议变更先对照[公共契约](../contracts/README.md)，保持 TypeScript、Rust 与 Python 对同一份[脱敏样例](../contracts/fixtures/v1/)的解释一致。
- 平台凭据、原生播放器与调度属于宿主。移交业务前对照[迁移条件](../docs/roadmap/migration.md)，区分模拟、离线回归和真实设备结果。
- 在仓库根目录执行 `make core-test`。涉及跨语言边界再运行 `make architecture-test PYTHON=python`。
