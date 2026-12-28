# Web workbench接口契约（最终实现）

> 历史记录，仅供追溯。文中的版本、路径和验证结果均以记录当时为准。[返回现行文档](../../README.md)。

以下接口已实现，均复用require_admin并位于/api/admin下；原有接口继续兼容。浏览器token只留内存；所有示例凭据均为合成fixture，不使用生产密钥。

## Features/works/operations（features agent）

- GET /api/admin/workbench/features -> {version:1, features:[{id,title,group,status,enabled,available,reason,operations:[{id,title,scopes,preview,execute,cancellable}],links:[]}]}。group固定cinema/enhance/tasks/storage/settings；状态available/disabled/unconfigured/unsupported/retired。
- GET /api/admin/workbench/works?query=&limit= -> {items:[{key,title,tmdb_id,media_type,year,season,variant}],total}。
- GET /api/admin/workbench/works/{key} -> {work,episodes,features,diagnostics}。key服务端生成且不接受文件路径；响应不返回私密媒体URL。
- POST /api/admin/workbench/preview JSON {operation_id,scope,parameters:{}} -> {preview_id,operation_id,scope,summary,changes,warnings,executable,expires_at}。预检执行真实只读检查，不能云写/AI/探针写。
- POST /api/admin/workbench/run JSON {preview_id,revision,idempotency_key} -> 202 {run_id,status}。仅执行预检冻结的参数；重新验证身份、源文件变化、锁与保护。
- GET skip-rules、POST skip-rules/reconcile：持久规则revision与未确认intent；reconcile只读核实。
- GET/PUT settings与GET/PUT/DELETE memory：严格字段与revision，详见workbench-preferences.md。

## Worker桥接（tasks agent提供，features agent调用）

函数automation_runner.enqueue_operation(operation_id,scope,parameters,revision,*,preview_id='',idempotency_key='',dry_run=False) -> {run_id,status,dry_run}。可协商签名但必须先通知其他agent。

固定白名单操作执行入口quark_vod.workbench_operations.execute_operation(operation_id,scope,parameters,*,emit,cancelled) -> JSON可序列化结果。由workbench_child在现有受控子进程门后调用。preview可把冻结/校验信息置parameters内部受控字段，不能接受原始客户端文件路径。features agent负责校验/保存预检记录，runner负责同队列执行与去重。

worker不保存未脱敏stdout；emit(event)发送有界结构化stage/message/count/progress/result/error。tasks agent负责严格解析/脱敏/有界保存。取消仅在操作明确支持的安全阶段；未知云写状态不盲杀。

## 任务观察/取消（tasks agent）

- GET /api/admin/automation/runs/{run_id} -> {run,...details}，包含结构化progress/result/events概要。
- GET /api/admin/automation/runs/{run_id}/events?after=0 -> {events,next_cursor,truncated}。
- POST /api/admin/automation/runs/{run_id}/cancel JSON {} -> {run_id,status,cancel_requested}。
- 旧POST /tasks/{task}/run增可选manual_run:true，让明确人工操作与enabled(定时)分离；退休auto_sync仍拒绝，不自动保存/改变任务开关。原revision/dry_run仍兼容。

## 前端构建/同源资源（web agent和主agent）

apps/admin/独立源码与构建，生成app/quark_vod/static/admin.html、admin-*.js、admin-*.css、admin-manifest.json（内容hash前12位命名、manifest version 1）。API服务只发布manifest白名单资源到/admin-assets/{name}；支持反代/services/vod前缀，不能泄露源码、目录或token。先复用既有原生HTML/CSS/JS与现有业务控制器，按功能模块拆分，不新增生产Node进程。

## 验收语义

代码支持/已配置/当前启用/最近验证分开呈现。readonly preview与dry_run排队演练不同。queued/running/complete/partial/busy/failed/timeout/interrupted/cancelled/unknown明确。生产夜间任务暂停状态与原设置revision保持，不因UI迁移重启调度。未配置集成返回明确原因，不返回假成功。
