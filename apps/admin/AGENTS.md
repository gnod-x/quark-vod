# Web 管理台与影院

- 只改 [src/](src/) 中的 Preact / TypeScript 源码及相关测试。由 [构建脚本](scripts/build.mjs) 生成服务端静态资源，不手改带哈希的产物。
- 布局、配色或组件看 [Web 设计规范](../../DESIGN.md)；用户目标看 [产品说明](../../PRODUCT.md)；页面行为看[交互细节](../../docs/web/page-behavior.md)，配置与草稿看[管理交互](../../docs/web/management-interactions.md)。
- 复用现有 HTTP 客户端、页面作用域和会话隔离，保留稳定控件 ID、键盘焦点、未保存草稿与危险操作确认。不要将管理员令牌持久化到浏览器。
- 联调时按需查[工作台边界](../../docs/architecture/web.md)和[会话规范](../../SECURITY.md)。生产由 Python 提供同源资源，不引入 Node 运行服务。
- 从仓库根目录执行 `make web-typecheck web-test web-build web-check` 和 `npm run lint-format -w @quark-vod/admin`。界面变更按[浏览器验证](../../CONTRIBUTING.md#浏览器与业务联调)选相关场景。构建与真实设备播放分开报告。
