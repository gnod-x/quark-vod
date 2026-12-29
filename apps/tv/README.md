# 电视客户端（首发目标，尚未实现）

首个目标是雷鸟 Android 电视上的**独立客户端**：不要求部署 Quark-VOD Python 服务端，但网盘、片目和元数据服务仍可能需要网络与授权。这里放 React Native TV 界面、遥控器焦点和应用装配；首发应优先接本地引擎和 Android 宿主能力，而不是先实现远程 Python API。复用[界面基础样式](../../packages/ui/src/index.ts)，通过[播放器接口](../../packages/player/src/index.ts)接入后续的 [Media3 适配](../../packages/player/android/)。业务统一走[公共 SDK](../../packages/sdk/src/index.ts)，本地引擎的原生绑定在 [core/bindings/android](../../core/bindings/android/)。

当前仅固定工程位置，尚不包含 Android 工程或 APK；Rust 核心和 Android 绑定也尚未实现生产业务。先按[独立电视主线](../../docs/roadmap/cross-platform.md#10-第一批可直接开工的任务)完成 TV0、P0a/P0b，再逐模块接入本地引擎。兼容性与独立运行验收见[实施计划](../../docs/roadmap/cross-platform.md)。
