# 资源身份解析验收

实现已提交并推送到 `dev`：`e5bb642828820017f10828368fe929fcd7cc2b19`。
用户随后授权本机部署，现役为 `3.7.0-source-identity-20261208`，版本 3.7.0 / schema 3。
行为协议见[资源身份解析](source-identity.md)。

## 已完成的独立复核

修复中英别名连写、决策缓存键、根目录确认、显式改编/剪辑标签、唯一未知电影误认、
账号切换、元数据变化、逐文件确认累加以及换源/恢复上下文不一致。
保留云写前精确文件、save intent、未知结果恢复、季锁与业务保护。

原始真实清单在禁止网络和云写的只读回放中，《甄嬛传》76 集各且仅命中对应文件；
五文件分享缺 E01、2015 美版不混入；综艺 6 个期数/上下段样本均精确匹配。
正式回放入口为 `tools/replay_source_identity.py`，运行参数由部署环境提供。

身份确认 API 覆盖根目录、单文件、CAS、文件替换、元数据/账号/分享隔离和撤销。
重启验收由 API 保存确认后，启动两个全新 Python 进程，从真实格式的本地 NFO 恢复
worker 上下文并复用 E02；不要求前季或全部分集 NFO 存在。

前端此前完整类型、149 项 Vitest、格式、build/check 已通过；本轮另复跑身份面板 4 项
和影院流程 96 项。确认界面 1440/390/320px × 浅深 6 组通过，76 行映射、手机44px按钮、
Escape/焦点返回、零溢出、零浏览器异常、零 token 持久化、零云写。
分享画像 48 状态、同季一致性 12 矩阵/72 状态、phase2 445 检查与 58 张截图、mobile
520 状态（含字体缩放与 WebKit）均通过。收据按最终应用及静态资源摘要归档。

## 包与运行验收

冻结的 433 个源码文件摘要为
`bbb62f7a2ced3844604a5d76833290bdcc45313193d3e9f9ed5c3bd4b189ca46`。
最终 sdist 解包后独立运行 76 套离线回归，1069 项 unittest 和文件名解析的 39 项自定义
断言全部通过。该结果覆盖本轮最后修复，不复用修复前的全量日志。本机验证 Python 3.12；
随后该实现提交的[云端 CI](https://github.com/gnod-x/quark-vod/actions/runs/48099734540)
frontend、Python 3.11/3.12/3.13、container 五个 job 也全部成功。

wheel/sdist 各在全新、仓库外、非 editable venv 通过 14 项安装检查；正式源码、两包及
两套安装的 114 个应用文件五方逐字节一致。各安装态使用真实 API、独立 worker 与
1440/390px Chromium，通过合成 NFO/字幕维护、任务幂等、取消、冻结冲突、事件、设置
revision、计划仍暂停与 CSP 禁止内联脚本检查，页面错误和横向溢出均为 0。

无网络、无宿主业务挂载的 UID10001 服务容器在只读根、256 MiB、128 PID、cap-drop ALL
和 no-new-privileges 下通过 health、Bearer 401/200、全部 10 个静态资源字节/hash、
CSP、默认任务/AI 关闭及 schema 3 检查。容器已退出，临时镜像按完整 ID 登记回收。
首轮安装态浏览器因工具 TMPDIR 路径过长而退出；改用容器短 `/tmp` 后，两个安装态的新
attempt 2 均完整通过，应用与测试未变。

wheel SHA-256：`79b8ca0d0162178f74016a03d27a17a2c88abbe25834b79632d95001b48ccf78`。

sdist SHA-256：`ffb8306c15d902a04b549e194db458cddfaf4407485932d2ee7dc7ede41e3953`。

必要制品、逐文件源码摘要、76 套日志、安装/容器收据、浏览器汇总及 10 张截图统一位于
[固定验收槽](/home/dong/.agent-context/verification/quark-vod-workbench/source-identity-latest/REPORT.md)。
此前唯一 UI 验收完整保留在该槽的 `prior-ui/`。验收后只补充本页与历史材料指针；应用、
静态资源及测试仍与冻结源码一致。临时目录、测试镜像和旧成功验收按统一保留规则回收，
固定清理报告为 `/home/dong/.local/state/ai-artifact-retention/latest.json`。

## 本机部署

复用已验收两包，新建固定 worker venv 和标记该实现提交的镜像，23 项运行依赖与原现役
逐项同版本，114 个应用文件一致。先停唯一 worker 并核对 cgroup 清空，再创建 SQLite
backup API 快照、切换 API，healthy 后启动新发行唯一 worker。切换及门禁共 68.907 秒。

14 张业务表逻辑摘要、13 项配置记录、搜索配置、19 个邻居容器及 Hub 运行身份保持，
新增转存 0。直连/Hub 各 10 个资源、Bearer 401/200、正式分集资料及 8 组桌面/手机浅深
浏览器检查通过；浏览器只读、无存储令牌、无异常和溢出，海报使用本地占位，不验外网图片。
实际 API 和 worker 已加载新身份模块；指定应用回滚为 `3.7.0-variety-match-20261208`，
只回退应用，保留数据库和后续用户活动。完整本机收据和边界见
[部署记录](/home/dong/projects/hometheater/docs/quark-source-identity-deployment.md)。

新 API 随后重新枚举真实分享：76 集各且仅命中独立对应文件，实际查包 handler 76 次与
精确文件身份一致；五文件分享仍缺 E01，2015 美版及错年份均拒绝。主库摘要保持。
生产尚无该作品目录/NFO；保存前上下文另以真实 TMDB 资料在隔离目录生成 78 份 NFO，
76 集核验通过后回收，不表示生产已入库。收据为现役发行
`verification/live-source-identity.json`，未转存、播放、预热或确认身份。

本轮没有真实夸克转存、媒体解码、用户终端播放或新的公开 Release。
