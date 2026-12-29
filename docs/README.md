# 文档导航

[项目首页](../README.md) · [开发与验证](../CONTRIBUTING.md) · [AI 开发入口](../AGENTS.md)

**先选任务，再读对应章节。** 下方“使用”和“开发”描述当前系统；路线图描述目标，归档记录过去。它们不是同一时点的说明。

## 使用与运维

| 我想…… | 入口 |
| --- | --- |
| 首次安装、配置局域网、排查连接 | [首次点播](../README.md#第一次点播) · [安装排错](quickstart.md#初始化和排错) · [局域网](quickstart.md#局域网与容器内下载) |
| 接入账号或搜索节点 | [网盘配置](quickstart.md#多网盘接入默认关闭) · [搜索源](user/search-plugins.md) · [通知](user/notification-settings.md) |
| 浏览片库、追更或处理未完成的转存 | [片库与追更](domains/unified-cinema.md#影院片库与追更) · [综艺选期](domains/variety.md) · [转存恢复](domains/transfer-recovery.md) |
| 升级、迁移或回滚 | [备份与回滚](quickstart.md#升级备份与回滚) · [旧部署迁移](user/unified-migration.md) · [离线重绑驱动锁](drive-plugins.md#离线重建锁绑定) |
| 确认访问权限与凭据边界 | [安全说明](../SECURITY.md) |

## 开发与维护

| 主题 | 现行文档 |
| --- | --- |
| 系统组成与运行方式 | [架构总览](architecture.md) · [服务端](../apps/server/README.md) · [配置与部署](architecture/runtime.md) |
| 产品与 Web | [产品定义](../PRODUCT.md) · [视觉规范](../DESIGN.md) · [前端工程](../apps/admin/README.md) · [页面交互](web/page-behavior.md) · [移动布局](web/filter-mobile-layout.md) |
| 工作台 | [页面与状态](web/frontend-workbench.md) · [管理交互](web/management-interactions.md) · [能力矩阵](web/workbench-coverage.md) · [维护操作](web/workbench-operations.md) · [手动阶段](web/workbench-manual-stages.md) · [偏好](web/workbench-preferences.md) |
| 搜索、识别与选片 | [搜索插件](domains/plugins.md) · [召回](domains/search-recall.md) · [作品身份](domains/source-identity.md) · [分享画像](domains/share-profile.md) · [同季锁源](domains/season-consistency.md) |
| 网盘与账号 | [公共流程](domains/multi-drive.md) · [驱动插件](drive-plugins.md) · [阿里](providers/alipan.md) · [115](providers/p115.md) · [天翼](providers/cloud189.md) · [百度](providers/baidu.md) |
| 转存与播放 | [换源发布](architecture/storage.md#安全换源) · [转存账本](architecture/storage.md#转存账本) · [转存恢复](domains/transfer-recovery.md) · [播放与媒体读取](architecture/playback.md) |
| 片库、追更与任务 | [统一影院](domains/unified-cinema.md) · [自动化](domains/automation.md) · [综艺](domains/variety.md) |
| Android TV 独立首发 | [独立电视主线与里程碑](roadmap/cross-platform.md) · [设备验收](roadmap/devices.md) · [SDK 现状](../packages/sdk/README.md) · [Rust 模块现状](../core/README.md) |
| 设备与跨语言接口 | [公共契约](../contracts/README.md) · [客户端 SDK](../packages/sdk/README.md) · [Rust 模块现状](../core/README.md) |
| 开发验证 | [架构决策](development/decisions.md) · [构建、回归和发布](../CONTRIBUTING.md) · [Spider 基准](development/spider-benchmark.md) · [样本格式](development/spider-benchmark-intake.md) |

## 计划与历史

- **规划中**：[跨平台路线图](roadmap/cross-platform.md)。是否交付以对应版本、实现和验证为准。
- **查版本**：[4.0.0 发行说明](releases/4.0.0.md) · [全部发行记录](releases/)。
- **追溯旧决策或复现问题**：[历史归档](archive/README.md)。含[早期 Spider 计划](archive/plans/spider-parity-plan.md)。历史报告不作为当前配置或开发要求。
