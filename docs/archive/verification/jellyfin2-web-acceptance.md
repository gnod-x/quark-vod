# one 隔离验收与交付

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

日期：2026-11-27；版本3.3.0a1，schema3。
这是用户授权的云端开发结果，不是本机生产切换或公共发布。

## 开发和架构

同一仓库，apps/admin/与Python API分目录、分构建和测试。构建后静态资源随Python包
同源提供；运行只需API和既有独立worker，最多2执行槽、同一共享队列。
Hub仍为统一入口，Jellyfin2负责正式播放/音轨字幕/观看状态。
完整范围见[功能矩阵](../../web/workbench-coverage.md)、[详细计划](../plans/jellyfin2-web-20261127.md)。

## one 上的材料

- 开发源码：/data/workspace/quark-vod-public-review-20261126
- 分支：feat/jellyfin2-web-20261127；精确commit见外部delivery-manifest.json
- 制品与SHA256SUMS：/data/workspace/jellyfin2-web-artifacts-20261127
- 测试日志/独立复审证据：/data/workspace/jellyfin2-web-evidence-20261127
- 运行环境/合成数据：/data/workspace/jellyfin2-web-acceptance-20261127
- 宿主兼容补丁：/data/workspace/jellyfin2-host-web-20261127

验收API/worker最终使用非editable wheel安装环境，package_file应落在
acceptance/runtime-venv/.../site-packages。live-report.json记录实际安装来源。
fixture.json、synthetic.env仅为合成身份，不包含生产凭据、数据库或媒体。
未公开新端口，不占用one既有8088预览或18099旧验收容器。

## 打开与验收

在有Instabox CLI的个人终端启动私有转发：

```sh
instabox port-forward one 18199
```

浏览器打开 `http://127.0.0.1:18199/admin#enhance`。
如果18199在本机占用，可用 `instabox port-forward one 18200:18199`，
浏览器改为18200。连接使用fixture.json中的synthetic_token，
令牌仅输入页面，不放在URL、截图或浏览器存储。查看方式：

```sh
instabox exec one -- 'cat /data/workspace/jellyfin2-web-acceptance-20261127/fixture.json'
```

建议按以下顺序验收：

1. 手机/桌面切换深浅主题，浏览五组导航；人员多操作卡按钮横排可读。
2. 增强维护选“验收剧集 (2026)”及作品/季/集范围，做只读审计；查看NFO/
   字幕/图片诊断及预览差异。改变范围/参数后旧预览应失效。
3. 勾选确认，提交任务；任务中心查看完整结果/阶段事件；刷新后重新认证，
   从历史或任务深链恢复。安全排队取消不应修改文件。
4. 集成设置保存一个非密钥字段，再用旧revision测试冲突保留输入。
   识别记忆新增/编辑/删除只影响未来识别，不触发刮削。
5. 查看所有缺配置/禁用能力解释，以及unknown只读核实入口；
   不应将未配置能力显示为成功，不应出现旧auto_sync启用按钮。
6. 检查任务设置：总计划、所有单任务计划、AI仍关闭；
   ai_night_worker没有因本次操作被恢复。

自动联调已修改部分合成字幕/NFO，因此再次预检可能无变更，这是正确结果。
需要重置时仅使用下述自有fixture脚本，不手动写入任何生产目录。

## 重启/重置隔离实例

当前processes.json记录supervisor/API/worker PID。停止前先核验PID对应命令行/
根目录与本fixture一致，避免PID复用误杀；不要向未知进程发送信号。
向确认后的supervisor发SIGTERM，它负责清理自有API和worker。
端口18199空闲后，在源码根用开发测试解释器运行：

```sh
.venv/bin/python tests/e2e/verify_workbench_live.py \
  --runtime-python /data/workspace/jellyfin2-web-acceptance-20261127/runtime-venv/bin/python \
  --root /data/workspace/jellyfin2-web-acceptance-20261127 --serve
```

长期验收启动可用nohup并将输出重定向到fixture目录的supervisor.log；
不需要心跳保活。脚本拒绝无SYNTHETIC_FIXTURE标记的非空目录，仍须核实根目录。
它仅重建自有base/合成状态，会重新执行联调并保留结果后等待退出。

## 已验证与未执行的边界

本轮实际完成的检查：

| 检查 | 结果 |
| --- | --- |
| Python3.11.17 / 3.12.15 / 3.13.5 | 每版46套件、648次执行，全部通过 |
| sdist解压源码、独立安装Python3.12 | 46套件、648次执行，全部通过 |
| wheel与sdist目录外非editable安装 | CLI/API/worker/鉴权/资源/默认关闭验证通过 |
| 前端Node与确定性构建 | 4单元测试、check/build通过 |
| 浏览器fixture | 390/1440×深浅4组，各40次API；旧业务两宽各30次API；无pageerror |
| 已安装wheel真实联调 | 41次HTTP检查、真实独立worker修改合成字幕/NFO，桌面/手机通过 |
| 容器 | uid/gid10001、只读根、256MiB、loopback端口、5资源hash和28能力/21操作通过 |
| 独立安全复审 | MKV长对白/恶意大读/旧实例地址/HTTP跳转/unknown核实等复现通过 |
| 宿主补丁 | 15基线hash、4目标hash、git apply、Handler/真实Node回归通过 |

精确Python版本、各套件执行数、浏览器结果、wheel/sdist与容器结果及hash，
以制品目录verification.json与evidence下原始日志为准。
Python的make test按脚本执行，部分脚本继承核心用例；累计次数不能称为独立用例数。
浏览器覆盖390/1440、深浅主题、旧业务、真实API/独立worker和合成文件修改；
本地HTTP/SQLite/EBML fixture覆盖插件、人员、日历和危险边界。

未复制或调用生产凭据/媒体/状态；真实AI、网盘保存/删除、生产Jellyfin写入、
头像实际下载、真实视频/FFmpeg/QSV解码、用户设备、IPTV/弹幕及最终公网路径
不在本轮云端隔离验证范围。本机生产未切换；旧公网Jellyfin路由的外部管理清理
仍取决于原路由管理凭据，不能把此候选交付视为旧公网路由已经删除。

## 生产验收后部署/回滚

按[发行说明](../../releases/3.3.0a1.md)停旧写入者、验证备份、同时升级API和worker。
先审查宿主补丁README，核验basehash并允许严格hash静态资源代理，
否则新页面模块无法通过旧Hub/hometheater代理。补丁在one中验证，不自动应用生产。
新增破坏性开关仍默认关闭；真实设备/外部依赖另按明确配置逐项验证，
不恢复旧实例或夜间计划。回滚保留后续用户状态与未知写收据，不盲目恢复旧数据库。
