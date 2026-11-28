# One V2 安装态隔离预览

V2 预览目标为 Instabox one 上 /data/workspace/quark-vod-ui-v2-preview，私有监听 127.0.0.1:18999。应用版本为 3.4.0a1 / schema 3；真实 Python API 和独立 worker 从同一 wheel 的非 editable runtime 运行，Node 仅用于构建。界面采用 Vite、Preact、strict TypeScript 与10个内容寻址资源。

本文件定义本轮实例的部署与核验方式。实际运行状态、wheel SHA256、进程身份、端口与最近验收，以预览目录 README.md 和固定发行 verification/preview-runtime.json 为准。源码测试通过不等于长驻预览已经安装，不复用 a4 的历史 PID、端口或资源数。

## 私有访问

在自己的电脑建立转发：

~~~sh
instabox port-forward one 18999
~~~

按 CLI 显示的本地地址打开 /admin。登录使用预览目录 README 记录的合成令牌；不要使用生产管理令牌。预览只监听 loopback，不发布公网端口。页面刷新后需要重新连接，会话令牌不写 DOM、URL 或浏览器存储。

## 安装与运行边界

- runtime/ 保存本轮 wheel 的独立安装及预览运行依赖。API、worker 和页面资源必须逐项匹配发行 application-payload.json。
- preview.py 是正式源码 tests/verify_workbench_live.py 的独立副本，不从随后清理的开发树导入应用。
- fixture/ 仅保存有 SYNTHETIC_FIXTURE 标记的自有合成作品、NFO、字幕、状态、保护数据库和进程身份，不挂载真实媒体、生产数据或生产凭据。
- API 与合成依赖仅监听所需 loopback 地址，worker 是同一安装环境中的单个独立进程；不启动生产调度或模型。
- 管理页及10个 JS/CSS 均来自安装包；页面 no-store、资源 immutable、no-referrer、严格 CSP 与未认证401分别核查。

预检、字幕清理、NFO 校准、ASS 转 SRT、幂等、取消与配置修改只作用于合成目录。真实云写入、AI、通知送达、用户设备播放及生产自然调度不在此验收范围。

## 核验与恢复

只读查看响应版本和安装版本：

~~~sh
instabox exec one -- 'curl -fsS http://127.0.0.1:18999/health'
instabox exec one -- '/data/workspace/quark-vod-ui-v2-preview/runtime/bin/python -BI -c "from quark_vod import __version__; print(__version__)"'
~~~

两者仍须与 README 记录的 supervisor/API/worker 实际 argv、cwd、启动时间及端口所属进程一致，不能只凭健康响应推断实例。One 暂停后先恢复机器，再检查端口和自有进程；端口占用时不重复启动、不终止未知进程，不运行保活循环。

若本实例已停止且端口空闲，使用 README 中的本轮恢复命令。启动前校验 wheel、preview.py、runtime 与来源摘要；脚本只允许重建自己标记的 fixture。旧 a4 预览属于独立历史实例，只有确认其身份并停止自有进程后才可清理。

## 验收证据与保留

源码证据包括 v2-global 的132组矩阵、12项导航、6项壳层；v2-library 的点播与设置；v2-maintenance 的业务、报告与请求竞态；v2-visual 的动态业务截图及每图来源哈希。最终视口截图单独记录，长截图的已知捕获缺口不作为视觉通过依据。额度阈值标签额外核对320宽度的二维边界。

发行 gate 记录 wheel/sdist 安装、逐文件 payload、安装态真实 API/worker 联调与受限容器。预览自己的验收结果保存在 fixture/evidence，最近运行身份保存在 README 与 verification/preview-runtime.json；详情见 [源码验收](web-ui-acceptance.md)及固定发行验证包。

现役预览依赖与 fixture 保留。下线先停止确属本实例的进程，再清理其自有目录；开发依赖、源码副本、构建缓存及过期验收按统一保留规则轮换。不要把合成预览当成本机生产实例。
