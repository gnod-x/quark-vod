# One 点播交互重构私有预览

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

2026-11-30，本轮在 Instabox one 的 `/data/workspace/quark-vod-ux-20261130` 开发与验收。应用基础版本仍为 3.5.2，包含未公开发行的 WebUI 修改，SQLite schema 保持 3；不能与已发布 v3.5.2 的原始资源混同。没有切换本机生产，也没有覆盖旧 one 预览。

## 打开预览

```sh
instabox port-forward one 19199
```

按 CLI 返回的本地地址打开 `/admin#cinema`。登录仅使用本轮合成令牌 `jellyfin2-one-synthetic-acceptance`，它对任何生产服务都无效。管理员令牌只在登录请求期间使用，登录后由隔离服务发放 HttpOnly 会话 Cookie，刷新页面可恢复会话。监听是 `127.0.0.1:19199`，未发布公网端口。

页首常驻“one 合成预览”。片库中的虚构剧集支持三个示例：第一集演示检索、提交、转存、准备入口与静音样本试播；第二集演示保留原入口、尚未重验；第三集演示失败原因与核验入口。所有影院搜索、候选、转存和订阅响应均为合成，不访问真实网盘或 TMDB。网页试播是本地生成的 8 秒静音 WAV，不是真实影片或编解码验收。

## 运行结构与保护

- `installed-wheel/` 为非 editable 应用安装，真实 Python API 与独立 worker 使用相同安装包。API 在 `127.0.0.1:19099`。
- `fixture/` 由 `tests/e2e/verify_workbench_live.py` 创建，含 SYNTHETIC_FIXTURE 标记、合成 NFO/字幕、只读保护数据库、状态与进程身份；没有生产配置、片库、Cookie 或密钥。
- `tests/e2e/serve_one_ui_preview.py` 在 19199 提供明确标注的影院演示响应，其余管理页代理到上述真实隔离 API。不是产品新增的生产服务，也不改变包的 API/worker 架构。
- HTML 与 10 个 hash 静态资源来自应用安装；预览仅在 HTML body 加合成提示，不注入脚本或样式，保持应用 CSP、同源与内存令牌规则。
- `test-runtime/` 为预览 supervisor、浏览器测试和合成响应依赖。现役 runtime、fixture 和正式源码保留；开发缓存与临时压缩包在收尾删除。

## 核验与恢复

```sh
instabox exec one -- 'curl -fsS http://127.0.0.1:19199/health'
instabox exec one -- 'cat /data/workspace/quark-vod-ux-20261130/fixture/processes.json'
```

健康只证明服务可达，还需核对实际 argv、cwd、启动时间、端口和安装静态 manifest。one 暂停后先恢复，再确认自有进程；不占用旧 18099、18199、18299、18391、18999，不终止未知进程，不跑保活循环。

进程停止且两个端口均空闲时，先启动真实 API/worker 合成 fixture：

```sh
cd /data/workspace/quark-vod-ux-20261130
PYTHONPATH=apps/server/src test-runtime/bin/python tests/e2e/verify_workbench_live.py \
  --runtime-python "$PWD/installed-wheel/bin/python" \
  --root "$PWD/fixture" --port 19099 --serve
```

此命令会重建自己标记的演示数据并重新验收；用另一个终端启动界面演示：

```sh
cd /data/workspace/quark-vod-ux-20261130
test-runtime/bin/python tests/e2e/serve_one_ui_preview.py --root "$PWD/fixture" --port 19199
```

只使用源自正式仓库的脚本，不依赖将被清理的本地临时目录。重启不是生产恢复，不导入旧数据库。验收详情与范围见 [WebUI 验收](../verification/web-ui-acceptance.md)；当前预览身份及资源指纹在 one 的 `evidence/ui-rebuild/` 和本机固定开发验收目录保存。
