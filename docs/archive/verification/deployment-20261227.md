# 2026-12-27 本机部署与验收

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

2026-12-27 18:49（上海时间），本机 API 与唯一 worker 启用 4.0.0-continuous-audit-20261227（仓库外：`../../releases/quark-vod/4.0.0-continuous-audit-20261227/SHA256SUMS`），8091 门户同步重启。应用回滚目标为 `4.0.0-review-repair-20261226`，须同时回退 API 与 worker，保留最新业务数据。宿主保留 `/etc/needrestart/conf.d/50-quark-vod.conf` 对 worker 的保护。

8099 直连与 8091 门户核对了 2,272 部片库的总数、分页及检索摘要，退出后 8 次凭据重放均返回 401。归属复检 83/83，实时搜索部分成功。详见受控切换与线上验收（仓库外：`../hometheater/docs/quark-vod-4-deployment.md#2026-12-27-持续审查版受控切换`）、发行与恢复材料（仓库外：`../hometheater/docs/artifact-recovery.md#当前部署与验收`）和固定验收报告（仓库外：`../../.agent-context/verification/quark-vod-workbench/continuous-audit-latest/REPORT.md`）。
