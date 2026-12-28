# 电视客户端（首个应用，尚未实现）

首个目标是雷鸟 Android 电视。这里放 React Native TV 界面、遥控器焦点和应用装配。复用[界面基础样式](../../packages/ui/src/index.ts)，通过[播放器接口](../../packages/player/src/index.ts)接入后续的 [Media3 适配](../../packages/player/android/)。业务统一走[公共 SDK](../../packages/sdk/src/index.ts)，本地引擎的原生绑定在 [core/bindings/android](../../core/bindings/android/)。

当前仅固定工程位置，尚不包含 Android 工程或 APK。兼容性验收见[实施计划](../../docs/roadmap/cross-platform.md#10-第一批可直接开工的任务)。
