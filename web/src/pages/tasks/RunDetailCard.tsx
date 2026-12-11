import { useEffect, useRef, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { date } from '../../core/format';
import { friendly } from '../../core/errors';
import { operationNames, runStates, stageNames, taskErrorNames } from '../../core/model';
import { navigate } from '../../state/router';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import ObiStrip from '../../components/ObiStrip';
import CalibratedGauge from '../../components/CalibratedGauge';
import ReportViewer from '../../components/ReportViewer';
import InlineNotice from '../../components/InlineNotice';
import { BusinessDialog } from '../../components/BusinessDialog';
import { activeRun, taskError, type Run, type RunDetail, type RunEvent } from './types';
interface Props { runId: string }
export function runTitle(run: Run): string {
  return run.operation_title || operationNames[run.operation_id || ''] || run.operation_id || (run.task === 'workbench' ? '工作台维护' : run.task) || run.job || '任务';
}
export default function RunDetailCard({ runId }: Props) {
  const { request } = usePageScope();
  const [data, setData] = useState<RunDetail | null>(null);
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [message, setMessage] = useState('正在读取任务状态与阶段事件…');
  const [busy, setBusy] = useState(false);
  const generation = useRef(0);
  const cursor = useRef(0);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>();
  const currentData = useRef<RunDetail | null>(null);
  const active = useRef(false);
  const pollRef = useRef<(force?: boolean) => Promise<void>>(async () => {});
  function clearTimer() { if (timer.current) clearTimeout(timer.current); timer.current = undefined; }
  async function poll(force = false) {
    clearTimer();
    if (!active.current || !runId || document.hidden && !force) return;
    const current = generation.current;
    try {
      const detail = await request<RunDetail>('/api/admin/automation/runs/' + encodeURIComponent(runId), { sequenceKey: 'run-detail' });
      if (!active.current || current !== generation.current) return;
      const updates = await request<{ events: RunEvent[]; next_cursor?: number }>('/api/admin/automation/runs/' + encodeURIComponent(runId) + '/events?after=' + cursor.current, { sequenceKey: 'run-events' });
      if (!active.current || current !== generation.current) return;
      currentData.current = detail;
      setData(detail); setMessage('');
      setEvents(prior => [...prior, ...(updates.events || [])].slice(-120));
      cursor.current = updates.next_cursor ?? cursor.current;
      if (activeRun(detail.run) && !document.hidden) timer.current = setTimeout(() => void pollRef.current(), 2000);
    } catch (error) { const text = taskError(error); if (text && current === generation.current) setMessage(text + ' 服务端任务仍可能继续，请重新连接状态核实。'); }
  }
  pollRef.current = poll;
  useEffect(() => {
    active.current = true; generation.current++; cursor.current = 0; currentData.current = null;
    setData(null); setEvents([]); setMessage('正在读取任务状态与阶段事件…');
    void pollRef.current(true);
    const visibility = () => { clearTimer(); if (!document.hidden && currentData.current && activeRun(currentData.current.run)) void pollRef.current(); };
    document.addEventListener('visibilitychange', visibility);
    return () => { active.current = false; generation.current++; clearTimer(); document.removeEventListener('visibilitychange', visibility); };
  }, [runId]);
  async function cancel() {
    const target = data;
    const current = generation.current;
    if (!target || busy || !target.cancellable || !activeRun(target.run)) return;
if (!await confirmDialog({ title: '请求安全取消此任务？', body: '已完成的修改不会回滚。正在进行的写入须等待任务到达安全边界，提交取消不代表写入立即停止。', details: [{ label: '任务', value: runTitle(target.run) }, { label: '范围', value: target.run.scope_summary || target.run.scope_label || '以任务冻结范围为准' }, {
      label: '任务 ID', value: runId }], confirmText: '请求安全取消', tone: 'danger' })) return;
    if (current !== generation.current || !active.current) return;
    setBusy(true);
    try {
      await request<unknown>('/api/admin/automation/runs/' + encodeURIComponent(runId) + '/cancel', { method: 'POST', body: '{}', sequenceKey: 'cancel-run' });
      if (current === generation.current) { notify('已提交安全取消请求，请核对任务最终状态。', 'info'); await poll(true); }
    } catch (error) { const text = taskError(error); if (text && current === generation.current) setMessage(text + ' 请刷新状态核实，勿假定写入已停止。'); }
    finally { if (current === generation.current) setBusy(false); }
  }
  const run = data?.run;
  const progress = data?.progress ?? run?.progress;
  const value = typeof progress === 'number' && Number.isFinite(progress) ? Math.min(100, Math.max(0, progress <= 1 ? progress * 100 : progress)) : null;
  return <BusinessDialog id="runDetailDialog" titleId="runDetailTitle" title="任务详情"
    closeId="runDetailClose" onClose={() => void navigate('#automation')}>
    <section id="runDetail" class="run-detail stack" tabIndex={-1}>
{run && <><div class="run-summary" role="status"><ObiStrip items={[{ label: '任务', value: runTitle(run) }, { label: '状态', value: runStates[run.status] || '结果待确认' }, { label: '冻结范围', value: run.scope_summary || run.scope_label || '以执行报告为准' }, {
      label: '配置快照', value: run.settings_revision != null ? '版本 ' + run.settings_revision : '未报告' }]} /></div><details class="run-identifiers"><summary>任务标识与配置快照</summary><p class="muted">任务 ID：{runId}</p></details>
      {value != null && <CalibratedGauge label="任务进度" value={value} max={100} marks={[{ value: 0, label: '开始' }, { value: 100, label: '完成' }]} />}
      {progress && typeof progress === 'object' && <ReportViewer value={progress} />}
      {(data.cancel_requested || run.cancel_requested) && <InlineNotice tone="warning" message="已请求取消，等待任务到达安全阶段；不能据此认为写入已经停止。" />}
      {run.status === 'partial' && <InlineNotice tone="warning" message="任务仅部分完成，请核对执行报告与保护状态后再决定后续操作。" />}
      {run.status === 'unknown' && <InlineNotice tone="warning" message="远端写入结果尚未确认，请核验保留的写入记录，不要重复提交写操作。" />}
<div class="run-detail-grid"><section class="run-events"><h3>阶段事件</h3>{events.length ? <ol class="task-events task-timeline run-timeline">{events.map((event, index) => <li key={`${event.cursor ?? index}-${event.stage || ''}`}><div class="task-event-heading"><strong>{
        stageNames[event.stage || ''] || event.stage || '阶段'}</strong><time class="task-event-time">{date(event.at || event.timestamp || event.created_at || event.time)}</time></div><span>{taskErrorNames[event.error_code || ''] || event.message || (event.error ? friendly({ error: event.error }
        ) : '阶段状态已更新')}</span>{event.count != null && <small>{event.error_code ? '失败 ' : '已处理 '}{event.count}{event.total != null ? ` / ${event.total}` : ''}{event.error_code ? ' 项' : ''}</small>}</li>)}</ol> : <p class="muted">尚无结构化阶段事件。原始上游日志不在浏览器显示。</p>}
      </section>
      {(data.result != null || run.result != null) && <details class="run-report" open><summary>执行报告</summary><ReportViewer value={data.result ?? run.result} /></details>}
      </div>
      {run.error && <InlineNotice tone="error" message={taskErrorNames[run.error] || friendly({ error: run.error })} />}
    </>}
    {message && <InlineNotice message={message} tone={run ? 'error' : undefined} />}
<div class="toolbar"><button type="button" class="button-secondary" data-action="refresh" disabled={busy} onClick={() => void poll(true)}>刷新详情</button>{
      data?.cancellable && run && activeRun(run) && !data.cancel_requested && !run.cancel_requested && <button type="button" class="button-danger" data-action="cancel" disabled={busy} onClick={() => void cancel()}>请求安全取消</button>}</div>
    <div class="dialog-return">
      <button type="button" class="button-secondary" data-action="close" onClick={() => void navigate('#automation')}>关闭详情</button>
    </div>
    </section>
  </BusinessDialog>;
}
