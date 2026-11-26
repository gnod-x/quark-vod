# Jellyfin2 Web 工作台

`web/src/` 是管理台前端权威源码，与 Python API 同仓，独立构建；生产只部署 Python API 和既有独立 worker，无 Node 服务。原生 ES 模块保留既有点播、精确文件、换源、追更、保护、搜索源、通知及任务模型控制器。

## 开发与构建

需要 Node 22 或更新兼容版本，仅使用 Node 内置模块，无 npm 运行时依赖，也不下载第三方前端代码。

```sh
npm --prefix web run build
npm --prefix web run check
npm --prefix web test
.venv/bin/python -m unittest discover -s tests -p test_web_build.py -v
.venv/bin/python tests/verify_unified_ui.py
.venv/bin/python tests/verify_workbench_ui.py
```

`build` 从源码生成 `app/quark_vod/static/admin.html`、五个内容寻址的 JS/CSS 文件及 `admin-manifest.json`；只删除旧的、符合本构建命名格式的资源。`check` 不修改文件，校验源码与已提交产物一致；`test` 运行路由、任务状态、脱敏和任务深链单元测试。两个浏览器脚本需要 Playwright 与 Chromium，均通过隔离 HTTP fixture 验证，不调用真实云写或 AI。

Manifest 为 `{version:1,entry:"admin.html",assets:["admin-<sha256前12位>.js",...]}`。所有模块依赖先生成、再填入其内容 hash，构建不含时间戳。API 只发布 manifest 白名单资源，服务端再核验内容 hash。构建产物与源代码一同提交、随 Python wheel/sdist 发布。不要手改 static 下的生成文件。

## 代码边界

- `index.html`：可访问页面结构、原有控件和稳定 ID。
- `admin.css`：继承 Operate 深色 cyan 系统，提供浅色主题与手机布局。
- `legacy.js`：现有业务控制器、内存认证与统一 API 包装。
- `workbench.js`：五组导航、能力目录、作品身份、范围、预检确认、任务详情与轮询。
- `configuration.js`：非密钥集成设置、单条识别记忆与 revision 冲突处理。
- `model.js`：固定路由、状态、脱敏与不含凭据的任务深链。

## 交互与安全契约

五组为影视、增强维护、任务中心、空间与保护、设置与诊断。旧 `#cinema/#automation/#overview/...` 深链继续保留；新增 `#tasks/<opaque-run-id>` 用于刷新后重连恢复任务详情。令牌只保留在页面内存，不放入 URL、浏览器存储或 iframe 消息。刷新必须重新连接。

资源使用相对 `admin-assets/`，API 路径通过现有 BASE 保留反代前缀，例如 `/services/vod`。`/admin/` 应由服务器重定向至不带尾斜杠的 `/admin`。设置中的集成入口只接受同源绝对路径；页面支持经过服务器校验的路径链接。

能力状态、代码支持、依赖配置、当前开启和最近验证分开显示。关闭或未配置能力仍可只读预检并解释原因；退役功能不提供执行入口。作品由服务端生成的 key 定位，不允许输入媒体文件路径或私密 URL。维护范围为作品/季/集，字幕提取要求具体单集；全库操作必须明确选择并展示全库范围。

预检不会调用 AI 或写云端。仅当 `executable` 为真且用户勾选核对框后可执行，提交冻结 preview ID、settings revision 和幂等 key。参数变化会使当前预检失效。跳过规则 revision 在读取规则时取得，用户不能手填。普通识别记忆编辑支持电影、剧集和历史合集，只改变未来识别，不触发刮削、同步或作品维护。片头片尾区展示已有规则和未确认意图；核实操作仅检查当前插件投影，不重发写入。

任务关闭页面后继续由服务端 worker 执行；重新连接通过深链或执行历史恢复。轮询获取有界结构化阶段事件，原始上游日志不显示。排队可取消，运行中只有服务器声明支持的任务提供安全取消。部分完成、繁忙、未知和中断均不显示为成功。取消不会承诺回滚已完成写入。

## 浏览器验收

`verify_unified_ui.py` 保留旧流程全部行为断言，覆盖手机 390/桌面 1440、反代前缀、配置冲突保留输入、季集版本、精确包内文件、换源、追更、晚到响应退出与失效认证。

`verify_workbench_ui.py` 覆盖四种宽度/主题组合、作品 key 与季集范围、JSON Schema 参数、规则 revision、只读预检与显式确认、任务排队/取消/重连恢复/部分完成、全库范围、识别记忆编辑删除、集成设置冲突和失败态。脚本在 `evidence/ui/` 保留合成 fixture 截图与 JSON 记录。Fixture 不能替代生产保护、真实设备播放、插件或外部模型可达性的验收。

## 实际 API 与独立 worker 联调

```sh
.venv/bin/python tests/verify_workbench_live.py
.venv/bin/python tests/verify_workbench_live.py --root /path/to/owned-synthetic-fixture --serve
```

默认模式在独立临时目录中创建纯合成 STRM/NFO/SRT/ASS、只读 Jellyfin 保护 SQLite 和仅 loopback 的 Sessions fixture，启动真实 API（127.0.0.1:18199）与独立 worker。通过实际 HTTP 与浏览器执行字幕清理、NFO 校准、ASS 转换，验证队列取消、幂等、修改后 409、结构化事件、模式/xattr/剧情/时间轴保留、设置和记忆 revision，以及所有定时开关仍关闭。无 mocked 应用路由，不访问云端或 AI。

默认退出清理进程和临时文件。`--root` 必须为空目录或本脚本创建的带 `SYNTHETIC_FIXTURE` 标记目录，只重建其自有 `base/`。`--serve` 保留仅本机可达的验收实例与 `evidence/live-report.json`、截图、PID 记录；不会发布公网端口。停止 supervisor 会依次停止 worker/API。示例认证值只用于隔离合成实例，不是生产凭据。最终交付仍需从构建 wheel 的隔离环境重跑。
