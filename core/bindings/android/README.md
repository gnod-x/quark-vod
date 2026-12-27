# Android 绑定（预留）

后续通过原生桥接将 [vod-engine](../../crates/vod-engine/) 暴露给[本地适配器](../../../packages/sdk/src/adapters/local/)。绑定负责批量调用、取消和资源释放，不依赖电视界面或播放器，也不传输媒体字节。
