# Web 应用与服务端的边界

[系统架构](../architecture.md) / Web 应用与服务端的边界

[产品目标](../../PRODUCT.md) · [视觉规范](../../DESIGN.md) · [页面状态与交互](../web/page-behavior.md) · [前端工程](../../apps/admin/README.md)

## 同源 WebUI V4（4.0.0）

`apps/admin/src/` 为唯一前端源码。Vite 8 构建 Preact/TypeScript strict 组件；点播及 11 个管理路由通过五个业务分片懒加载，管理导航分为三组。共享 core 管理唯一 HTTP、会话 epoch、per-key 请求序列、AbortController 与格式化；Signals 管理内存会话、主题、路由、确认框、反馈和后台任务，页面使用统一 scope/dirty hooks。

V4 使用全宽影院与管理工作台双模式壳层；桌面管理侧栏、吸顶顶栏、手机遮罩抽屉与浅深主题共用设计系统。桌面全部功能面板和移动抽屉共用焦点循环、背景 inert 与关闭回焦，关联实际面板 ID；抽屉内部纵向滚动。影院作品/选集与真实四步进度组成主从双栏，顶栏由页面发布的真实 Hero 可见性驱动。搜索、配置及维护以就近反馈和业务弹窗组织；断点和具体视觉以 `DESIGN.md` 为准，生产仍不运行 Node。

`apps/admin/scripts/build.mjs` 对 Vite 中间产物拓扑排序，先重写依赖，再以最终文件字节 SHA-256 前 12 位命名。当前生成 10 个资源（9 JS、1 CSS），构建限定 8–12，API/Hub 白名单上限仍为 32。静态及反引号动态 import 都必须闭合到 manifest；`--check` 无写入逐字节核对，不接受未 hash 原资源名。HTML 只使用相对 `admin-assets/`，保留静态版本锚点，拒绝内联脚本和样式。Node 仅为构建/测试依赖，运行态仍是 Python 静态响应。

管理 API 兼容 Bearer 请求。工作台通过登录换取 HttpOnly、SameSite=Strict 会话，管理操作续期，30 天无操作后过期。Cookie 写操作检查同源 Origin。服务端按登录标识吊销全部续期副本，页面区分已确认退出、吊销存储失败与无法确认。详见[会话与恢复约束](../../SECURITY.md)。

影院各栏目、搜索和详情共用 `#cinema`。路由器只向浏览器历史写入索引与规范化 hash。`state/cinemaHistory.ts` 在内存中保留最近 50 条离开的影院视图，关联栏目筛选、滚动位置和焦点。进入作品时保存搜索关键词、作品结果与纠错信息，网盘分享、片源和操作凭据不随历史条目保存。刷新、退出和重连均清空内存记录。

影院分片库与作品详情；选作品/季集/版本清理旧片源和播放器，海报缺失或失败使用确定性深色文字封面。未完成任务跨页恢复完整作品与任务上下文，登出后不恢复旧会话任务；试播只允许同源 `/play` 并保留反代 BASE。任务中心记录独立显示只读 `operation_title` 和安全 `scope_summary`，有活动任务且页面可见时轻量轮询；这两个字段不写回运行存储，不包含路径或 URL。

能力目录保留四维真实状态，并显式返回 `domain` 与 `scope_mode`，前端不靠正则猜测。维护只接受服务端登记作品或全局 scope；范围/参数变化作废预检，执行仍提交冻结 `preview_id`、revision、幂等 key，复用原共享 worker 队列。外部库只读 WAL-aware 访问、原 library/work 锁、观看/收藏保护、原子元数据写入和未知 intent 阻断均保留；没有任意命令/路径/URL 执行器或直接 Jellyfin SQL writer。

集成、任务、通知和识别记忆保持独立 revision。Sources 的 revision 为 snapshot fingerprint：GET 返回、V2 PUT 提交，在注册表 RLock 与配置旁共享 flock 内重新读取、比较并原子替换；409 保留编辑输入。旧省略 revision 的调用仍兼容，磁盘配置仍 `{version,nodes}`。该 CAS 不改变媒体锁、队列或 SQLite schema。通知 token 只写，成功保存清空新输入；测试 429 保留 Retry-After，不自动重试。

工作台设置与识别记忆文件独立于 SQLite schema 4；记忆编辑只影响未来识别。`auto_sync` 永久退役，人工单次运行不启用计划。实现细节见[前端开发](../../apps/admin/README.md)、[统一职责](../domains/unified-cinema.md)、[能力覆盖](../web/workbench-coverage.md)、[维护操作](../web/workbench-operations.md)和[偏好](../web/workbench-preferences.md)。隔离、发行包、容器、实际代理和设备播放各自验证，不能以 UI 或 fixture 成功推断部署完成。
