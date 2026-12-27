# Android 播放器适配位置

TV 与手机后续从这里接入 Media3。只接收[播放器接口](../src/index.ts)中的会话和时间，原生层负责 Range、音轨、字幕与渲染；不把媒体字节交给 JS。尚未引入 Android 工具链。
