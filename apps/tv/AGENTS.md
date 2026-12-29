# Android TV 客户端

- 首发产品目标是电视端独立运行，不依赖 Quark-VOD Python 服务端；“独立”不等于断网，网盘、片目与元数据服务可能需要外网及用户授权。远程 Python API 是可选模式。
- 先按[独立电视主线](../../docs/roadmap/cross-platform.md)执行 TV0 → P0a/P0b → P1/P3 → P4。目标设备、安装渠道、固件、Android API 和 ABI 都以实际记录为准，不由模拟器推断。
- 当前目录只有说明，没有 Android 工程或 APK；[SDK](../../packages/sdk/README.md)有用例/契约/远程只读适配器，但播放是测试引擎；[Rust workspace](../../core/README.md)除契约模型外尚无生产业务实现。不得把占位接口或测试替身写成已交付能力。
- 电视负责遥控器焦点和返回、客户端装配、本机状态及 Media3 播放器适配；业务规则按样例逐项接入本地引擎，不能在 UI 另写身份/排序/转存规则。原生媒体读取由受控播放器数据源负责，不把网盘凭据或临时直链放入普通页面状态或日志。
- 使用合成目录、获授权测试媒体和合成凭据。分别报告静态检查/单测、模拟器结果和目标电视实测；TV0 样机通过不等于独立网盘、搜索、保存或完整点播已通过。
- Android TV 改动按任务运行 SDK/播放器测试与类型检查；涉及跨语言契约或核心绑定时运行 make architecture-test PYTHON=python。具体验收以[设备与播放验证](../../docs/roadmap/devices.md)为准。
