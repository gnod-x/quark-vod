# 跨端契约

- [v1/engine.ts](v1/engine.ts) 是 SDK 的公开类型入口。读片库和发起点播是两个端口，支持前者不代表支持后者。
- [schemas/v1/](schemas/v1/) 保存按协议主版本划分的 JSON Schema。目前覆盖[点播意图](schemas/v1/playback-intent.schema.json)的传输结构，不代表已实现受理接口，也不代替授权和有效期校验。
- [fixtures/v1/](fixtures/v1/) 只放脱敏、可复现的跨语言样例。[selection.json](fixtures/v1/selection.json) 中 A 是 HDR10+，B 是 SDR，选择的是 B。SDK、Python 和 Rust 测试读取同一文件。

新增协议版本时同步维护对应的类型、Schema 和样例，不复制到各客户端。根目录运行 `make architecture-test` 核对已实现的边界；其中 Rust 测试将模型推导出的 Schema 与仓库版本比较。
