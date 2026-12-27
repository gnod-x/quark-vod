import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import type { JSX } from 'preact';
import { useDirty, usePageScope } from '../../core/hooks';
import { date, describeCron, validateCron } from '../../core/format';
import { friendly } from '../../core/errors';
import { runStates } from '../../core/model';
import { navigate } from '../../state/router';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import ResponsiveTable from '../../components/ResponsiveTable';
import InlineNotice from '../../components/InlineNotice';
import { DialogDisclosure, revealInvalidField } from '../../components/DialogDisclosure';
import RunDetailCard, { runTitle } from './RunDetailCard';
import { activeRun, taskError, type AiSettings, type AutomationSettings, type Job, type JobSettings, type Run, type RunsResponse } from './types';

const reasoningLabels: Record<string, string> = { probe: '模型可用性探测', subtitle: '字幕清洗', people: '演职员资料', plot: '剧情与看点', filename: '文件名识别' };
const validSchedules = (schedules: string[]) => schedules.length > 0 && schedules.every(validateCron);
export default function AutomationPage({ runId }: { runId?: string }) {
  const { request } = usePageScope();
  const [draft, setDraft] = useState<AutomationSettings | null>(null);
  const [baseline, setBaseline] = useState('');
  const [jobs, setJobs] = useState<Job[]>([]);
  const [runs, setRuns] = useState<RunsResponse | null>(null);
  const [busy, setBusy] = useState(false);
  const [loadingRuns, setLoadingRuns] = useState(false);
  const [message, setMessage] = useState('正在读取任务与模型配置…');
  const [failed, setFailed] = useState(false);
  const [open, setOpen] = useState(true);
  const [activeDialog, setActiveDialog] = useState('');
  const [saveNotice, setSaveNotice] = useState({ message: '', failed: false });
  const [view, setView] = useState<'runs' | 'settings'>('runs');
  const tabs = useRef<HTMLDivElement>(null);
  const active = useRef(true);
  const latestRuns = useRef<Run[]>([]);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>();
  const settingsDisclosure = useRef<HTMLDetailsElement>(null);
  const form = useRef<HTMLFormElement>(null);
  const firstView = useRef(true);
  const dirty = Boolean(draft && JSON.stringify(draft) !== baseline);
  useDirty('automation', dirty);
  const clearTimer = () => { if (timer.current) clearTimeout(timer.current); timer.current = undefined; };
  const loadRuns = useCallback(async () => {
    clearTimer(); setLoadingRuns(true);
    try {
      const result = await request<RunsResponse>('/api/admin/automation/runs', { sequenceKey: 'runs' });
      if (!active.current) return;
      setRuns(result); latestRuns.current = result.runs || [];
      if (!document.hidden && latestRuns.current.some(activeRun)) timer.current = setTimeout(() => void loadRuns(), 5000);
    } catch (error) { const text = taskError(error); if (text && active.current) { setMessage(text); setFailed(true); } }
    finally { if (active.current) setLoadingRuns(false); }
  }, [request]);
  async function loadSettings(force = false) {
    if (busy) return;
    if (force && dirty && !await confirmDialog({ title: '重新读取任务设置？', body: '重新读取将放弃未保存的计划与模型输入。请先复制需要保留的内容。', confirmText: '放弃修改并重新读取' })) return;
    if (!active.current) return;
    setBusy(true); setFailed(false);
    try {
      const [settings, catalog] = await Promise.all([
        request<AutomationSettings>('/api/admin/automation', { sequenceKey: 'settings' }),
        request<{ jobs: Job[] }>('/api/admin/automation/jobs', { sequenceKey: 'jobs' }),
      ]);
      if (!active.current) return;
      setDraft(settings); setBaseline(JSON.stringify(settings)); setJobs(catalog.jobs || []);
      setMessage('已读取配置版本 ' + settings.revision + (settings.source === 'defaults' ? ' · 尚未保存。' : '。'));
    } catch (error) { const text = taskError(error); if (text && active.current) { setMessage(text); setFailed(true); } }
    finally { if (active.current) setBusy(false); }
  }
  useEffect(() => {
    active.current = true;
    // Runs has a single initial owner; settings loading never cascades into another runs request.
    void loadSettings(); void loadRuns();
    const visibility = () => { clearTimer(); if (!document.hidden && latestRuns.current.some(activeRun)) void loadRuns(); };
    document.addEventListener('visibilitychange', visibility);
    return () => { active.current = false; clearTimer(); document.removeEventListener('visibilitychange', visibility); };
  }, [request, loadRuns]);
  function update<K extends keyof AutomationSettings>(key: K, value: AutomationSettings[K]) { setDraft(current => current ? { ...current, [key]: value } : current); }
  function updateAi<K extends keyof AiSettings>(key: K, value: AiSettings[K]) { if (draft) update('ai', { ...draft.ai, [key]: value }); }
  function updateJob(id: string, value: Partial<JobSettings>) { if (draft && id !== 'auto_sync') update('tasks', { ...draft.tasks, [id]: { ...draft.tasks[id], ...value } }); }
  function scheduleInput(event: JSX.TargetedInputEvent<HTMLTextAreaElement>, id: string) {
    const schedules = event.currentTarget.value.split('\n');
    event.currentTarget.setCustomValidity(validSchedules(schedules.map(value => value.trim()).filter(Boolean)) ? '' : '请填写有效五段 cron；支持数字、*、范围、逗号和步长。');
    updateJob(id, { schedules });
  }
  function selectView(next: 'runs' | 'settings') {
    if (next === view) return;
    setView(next);
  }
  useLayoutEffect(() => {
    if (firstView.current) {
      firstView.current = false;
      return;
    }
    const element = tabs.current;
    if (!element) return;
    const topbarHeight = Number.parseFloat(
      getComputedStyle(document.documentElement).getPropertyValue('--topbar-height'),
    ) || 0;
    const top = window.scrollY + element.getBoundingClientRect().top - topbarHeight;
    window.scrollTo({ top: Math.max(0, top), behavior: 'instant' });
  }, [view]);
  function revealSettingsField(field: HTMLElement) {
    selectView('settings');
    setOpen(true);
    if (settingsDisclosure.current) settingsDisclosure.current.open = true;
    setActiveDialog(field.closest('.dialog-disclosure')?.id || '');
  }
  const dialogState = (id: string) => ({
    open: activeDialog === id,
    onOpenChange: (value: boolean) => setActiveDialog(value ? id : ''),
  });
  async function save() {
    if (!draft || busy) return;
    const invalidJob = jobs.find(job => job.id !== 'auto_sync' && draft.tasks[job.id] && !validSchedules(draft.tasks[job.id].schedules.map(value => value.trim()).filter(Boolean)));
    if (invalidJob) {
      const input = form.current?.querySelector<HTMLTextAreaElement>(`[data-job="${invalidJob.id}"] [data-field="schedules"]`);
      input?.setCustomValidity('请填写有效五段 cron（分 时 日 月 星期）。');
      revealInvalidField(form.current, revealSettingsField);
      const text = '请修正 ' + invalidJob.label + ' 的时间表，输入已保留。';
      setMessage(text); setFailed(true); setSaveNotice({ message: text, failed: true });
      return;
    }
    setBusy(true); setFailed(false);
    const tasks = Object.fromEntries(Object.entries(draft.tasks).map(([id, task]) => [id, { ...task, enabled: id === 'auto_sync' ? false : task.enabled, schedules: task.schedules.map(value => value.trim()).filter(Boolean) }]));
    try {
const result = await request<AutomationSettings>('/api/admin/automation', { method: 'PUT', sequenceKey: 'settings-save', body: JSON.stringify({ revision: draft.revision, enabled: draft.enabled, timezone: draft.timezone.trim(), ai: { ...draft.ai,
        base_url: draft.ai.base_url.trim(), primary_model: draft.ai.primary_model.trim(), fallback_models: draft.ai.fallback_models.map(value => value.trim()).filter(Boolean) }, tasks }) });
      if (!active.current) return;
      setDraft(result); setBaseline(JSON.stringify(result)); setMessage('任务与模型配置已保存 · 版本 ' + result.revision + '。');
      setSaveNotice({ message: '任务与模型配置已保存 · 版本 ' + result.revision + '。', failed: false }); notify('任务与模型配置已保存。', 'success');
    } catch (error) { const text = taskError(error); if (text && active.current) { const message = text + ' 当前输入已保留；版本冲突请重新读取后人工合并。';
      setMessage(message); setFailed(true); setSaveNotice({ message, failed: true }); } }
    finally { if (active.current) setBusy(false); }
  }
  async function runJob(job: Job, dry: boolean) {
    if (!draft || dirty || busy || job.id === 'auto_sync') return;
if (!dry && !await confirmDialog({ title: '单次运行“' + job.label + '”？', body: '此次人工运行可能调用模型、转存或维护片库，仍受现有保护控制。不会启用任何定时计划。', details: [{ label: '任务', value: job.label }, { label: '配置版本', value: String(draft.revision) }, { label: '当前计划',
      value: draft.tasks[job.id]?.enabled ? '已启用，保持原状' : '已暂停，保持暂停' }], confirmText: '单次运行' })) return;
    if (!active.current) return;
    setBusy(true); setFailed(false);
    try {
      const result = await request<{ run_id: string }>('/api/admin/automation/tasks/' + encodeURIComponent(job.id) + '/run', { method: 'POST', sequenceKey: 'manual-run', body: JSON.stringify({ revision: draft.revision, dry_run: dry, manual_run: true }) });
      if (!active.current) return;
      notify((dry ? '预演' : '单次任务') + '已排队，计划开关保持原状。', 'success'); await loadRuns(); await navigate('#tasks/' + encodeURIComponent(result.run_id));
    } catch (error) { const text = taskError(error); if (text && active.current) { setMessage(text); setFailed(true); } }
    finally { if (active.current) setBusy(false); }
  }
  const worker = runs?.worker;
  const workerNames: Record<string, string> = { running: '运行中', idle: '等待任务', stopped: '已停止', starting: '正在启动', not_started: '尚未启动' };
  const stale = worker?.updated_at && Date.now() - Date.parse(worker.updated_at) > 15000;
  const runList = runs?.runs || [];
  const activeCount = runList.filter(activeRun).length;
  const readyCount = runList.filter(run => ['complete', 'partial', 'dry_run'].includes(run.status)).length;
  const attentionCount = runList.filter(run => ['failed', 'timeout', 'timed_out', 'interrupted', 'unknown'].includes(run.status)).length;
  const columns = [
    { key: 'task', label: '任务', render: (run: Run) => <><strong>{run.operation_title || jobs.find(job => job.id === (run.task || run.job))?.label || runTitle(run)}</strong><small>{run.scope_summary || run.scope_label || '未报告范围'}</small></> },
    { key: 'status', label: '状态', render: (run: Run) => <span class={'chip ' + run.status}>{runStates[run.status] || '结果待确认'}</span> },
    { key: 'started', label: '开始', render: (run: Run) => date(run.started_at) },
    { key: 'finished', label: '结束', render: (run: Run) => date(run.finished_at) },
    { key: 'result', label: '结果', render: (run: Run) => (run.dry_run ? '预演 · ' : '') + ((run.error ? friendly({ error: run.error }) : '') || (run.exit_code != null ? '退出码 ' + run.exit_code : activeRun(run) ? '等待执行结果' : '暂无退出信息')) },
    { key: 'actions', label: '操作', render: (run: Run) => run.run_id || run.id ? <button type="button" class="button-secondary" onClick={() => void navigate('#tasks/' + encodeURIComponent(run.run_id || run.id || ''))}>查看详情</button> : '无详情 ID' },
  ];
  return <div class="stack automation-page">
    <div class="page-heading"><div><h1>任务中心</h1><p>查看执行记录与安全取消，单次运行与定时计划分别控制。</p></div>{view === 'settings' && <button id="automationReload" type="button" class="button-secondary" disabled={busy} onClick={() => void loadSettings(true)}>重新读取设置</button>}</div>
    <div id="automationMessage"><InlineNotice message={view === 'settings' || failed ? message : ''} tone={failed ? 'error' : undefined} /></div>
    <dl class="metrics-strip automation-kpis" aria-label="任务状态总览">
      <div><dt>进行中</dt><dd>{runs ? activeCount : '—'}</dd><small>{worker?.status ? '排队与执行中的记录 · ' + (workerNames[worker.status] || '状态未知') : '工作进程状态待读取'}</small></div>
      <div><dt>已完成</dt><dd>{runs ? readyCount : '—'}</dd><small>当前记录中的完成与部分完成</small></div>
      <div class={attentionCount ? 'needs-attention' : ''}><dt>需关注</dt><dd>{runs ? attentionCount : '—'}</dd><small>失败、中断或结果待确认</small></div>
      <div><dt>调度配置</dt><dd>{draft ? draft.enabled ? '已启用' : '已暂停' : '读取中'}</dd><small>{dirty ? '尚有未保存修改' : draft ? '设置保存状态' : '等待配置读取'}</small></div>
    </dl>
    <div ref={tabs} class="automation-tabs" role="tablist" aria-label="任务中心视图"
      onKeyDown={event => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        const next = event.key === 'Home' ? 'runs' : event.key === 'End' ? 'settings' : view === 'runs' ? 'settings' : 'runs';
        selectView(next);
        tabs.current?.querySelector<HTMLButtonElement>(next === 'runs' ? '#automationRunsTab' : '#automationSettingsTab')?.focus();
      }}>
      <button id="automationRunsTab" type="button" role="tab" aria-selected={view === 'runs'}
        aria-controls="automationRunsPanel" tabIndex={view === 'runs' ? 0 : -1} onClick={() => selectView('runs')}>
        执行记录<span class="automation-tab-count">{runs ? runList.length : '—'}</span>
      </button>
      <button id="automationSettingsTab" type="button" role="tab" aria-selected={view === 'settings'}
        aria-controls="automationSettingsPanel" tabIndex={view === 'settings' ? 0 : -1} onClick={() => selectView('settings')}>
        计划设置{dirty && <span class="automation-tab-count">未保存</span>}
      </button>
    </div>
    <div class="automation-panels">
    <section id="automationRunsPanel" class="surface section" role="tabpanel"
      aria-labelledby="automationRunsTab" hidden={view !== 'runs'}>
      <div class="section-head"><h2>执行记录</h2><button id="automationRefreshRuns" type="button" class="button-secondary" disabled={loadingRuns} onClick={() => void loadRuns()}>刷新记录</button></div>
      <p id="automationWorker" class="muted">{worker?.status ? `上次上报：${workerNames[worker.status] || '状态未知'} · ${date(worker.updated_at)}${stale ? ' · 上报已过期，当前状态待确认。' : ''}` : '任务进程尚无运行记录。'}{runs?.max_active != null ? ` · 并发预算 ${runs.max_active}` : ''}</p>
      <ResponsiveTable id="automationRuns" columns={columns} rows={runs?.runs || []} rowKey={run => run.id || run.run_id || ''} loading={!runs && loadingRuns} empty="尚无执行记录。作品维护或计划任务运行后可在这里查看进度与报告。" /></section>
    <section id="automationSettingsPanel" role="tabpanel" aria-labelledby="automationSettingsTab" hidden={view !== 'settings'}>
    <details ref={settingsDisclosure} id="automationSettingsDisclosure" class="surface section settings-disclosure"
      open={open} onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>计划与 AI 模型设置{dirty ? ' · 有未保存修改' : ''}</summary>
      <p class="muted">保存后在下次任务启动时生效。人工单次运行保持原有计划开关。</p>
      <form id="automationForm" ref={form} noValidate onSubmit={event => {
        event.preventDefault();
        if (revealInvalidField(form.current, revealSettingsField)) {
          const message = '请修正设置中的无效字段，输入已保留。';
          setMessage(message); setFailed(true); setSaveNotice({ message, failed: true });
          return;
        }
        void save();
      }}>
        <fieldset id="automationFields" class="plain-fieldset stack" disabled={!draft}>
          <fieldset class="plain-fieldset settings-section scheduler-settings" disabled={busy}>
            <div class="settings-intro"><h3>定时调度</h3><p>总开关与每项计划共同决定是否自动运行。</p></div>
            <div class="form-grid">
              <label class="check"><input id="schedulerEnabled" type="checkbox" checked={draft?.enabled || false}
                onChange={event => update('enabled', event.currentTarget.checked)} />启用定时调度</label>
              <label class="field">时区<input id="schedulerTimezone" required value={draft?.timezone || ''}
                onInput={event => update('timezone', event.currentTarget.value)} /></label>
            </div>
          </fieldset>
          <div id="automationJobs" class="job-grid">
            {jobs.map(job => {
              const settings = draft?.tasks[job.id];
              if (!settings) return null;
              const schedules = settings.schedules.map(value => value.trim()).filter(Boolean);
              const valid = validSchedules(schedules);
              const retired = job.id === 'auto_sync';
              return <article key={job.id} class={'automation-job' + (retired ? ' automation-retired' : '')} data-job={job.id}>
                <div class="automation-job-summary"><h3>{job.label}</h3>
                  <span class={'chip ' + (retired ? 'retired' : settings.enabled ? 'complete' : 'disabled')}>
                    {retired ? '已退役 · 只读' : settings.enabled ? '计划已启用' : '计划已暂停'}
                  </span>
                </div>
                <p class={'automation-job-schedule' + (!valid ? ' cell-error' : '')}>
                  {schedules.map(describeCron).join('；') || '尚未设置时间表'}
                </p>
                {retired ? <p class="muted">历史时间表：{settings.schedules.join('；') || '未设置'} · 不可编辑或运行。</p> : <>
                  <div class="toolbar job-actions">
                    <button type="button" class="button-secondary" data-run="true" disabled={busy || dirty}
                      onClick={() => void runJob(job, false)}>运行一次</button>
                    <button type="button" class="button-ghost" data-run="true" disabled={busy || dirty}
                      onClick={() => void runJob(job, true)}>预演检查</button>
                  <DialogDisclosure id={`jobEditor-${job.id}`} title={`${job.label} · 计划与运行预算`}
                    className="job-edit" label="编辑" disabled={busy} {...dialogState(`jobEditor-${job.id}`)}>
                    <p class="muted job-description">{job.description}</p>
                    <label class="check"><input type="checkbox" data-field="enabled" checked={settings.enabled}
                      onChange={event => updateJob(job.id, { enabled: event.currentTarget.checked })} />允许按计划自动运行</label>
                    <div class="form-grid">
                      <label class="field">执行时间（cron，每行一条）<textarea required rows={2} data-field="schedules"
                        ref={element => element?.setCustomValidity(valid ? '' : '请填写有效五段 cron（分 时 日 月 星期）。')}
                        aria-invalid={!valid} value={settings.schedules.join('\n')} onInput={event => scheduleInput(event, job.id)} /></label>
                      <label class="field">最长运行时间（秒）<input type="number" required min={10} max={21600} step={1}
                        data-field="timeout" value={settings.timeout_seconds}
                        onInput={event => updateJob(job.id, { timeout_seconds: Number(event.currentTarget.value) })} /></label>
                    </div>
                    <InlineNotice message={saveNotice.message} tone={saveNotice.failed ? 'error' : undefined} />
                    <div class="toolbar save-bar">
                      <button type="submit" class="button-primary" disabled={busy || !dirty}>保存任务与模型设置</button>
                      <span class="muted">关闭保留本页输入；保存后在下次运行时生效。</span>
                    </div>
                  </DialogDisclosure>
                  </div>
                </>}
              </article>;
            })}
          </div>
          <DialogDisclosure id="automationAiDisclosure" title="AI 模型与进阶推理设置" className="settings-disclosure" disabled={busy}
            {...dialogState('automationAiDisclosure')}>
            <p class="muted">模型 endpoint、主备模型与各类任务的思考强度。凭据沿用服务端配置。</p>
            <label class="check"><input id="automationAiEnabled" type="checkbox" checked={draft?.ai.enabled || false}
              onChange={event => updateAi('enabled', event.currentTarget.checked)} />允许任务使用 AI</label>
            <div class="form-grid">
              <label class="field">API 地址<input id="automationBaseUrl" type="url" required={draft?.ai.enabled}
                value={draft?.ai.base_url || ''} onInput={event => updateAi('base_url', event.currentTarget.value)} /></label>
              <label class="field">主模型 ID<input id="automationPrimary" required={draft?.ai.enabled}
                value={draft?.ai.primary_model || ''} onInput={event => updateAi('primary_model', event.currentTarget.value)} /></label>
              <label class="field field-wide">备用模型（每行一个）<textarea id="automationFallback"
                value={(draft?.ai.fallback_models || []).join('\n')}
                onInput={event => updateAi('fallback_models', event.currentTarget.value.split('\n'))} /></label>
            </div>
            <div id="reasoningFields" class="form-grid">
              {Object.entries(reasoningLabels).map(([key, title]) => <label key={key} class="field">{title} · 思考强度
                <select id={'reasoning-' + key} value={draft?.ai.reasoning[key] || 'low'}
                  onChange={event => { if (draft) updateAi('reasoning', { ...draft.ai.reasoning, [key]: event.currentTarget.value }); }}>
                  {[['none', '关闭'], ['low', '低'], ['medium', '中'], ['high', '高']].map(([value, label]) =>
                    <option key={value} value={value}>{label}</option>)}
                </select>
              </label>)}
            </div>
            <InlineNotice message={saveNotice.message} tone={saveNotice.failed ? 'error' : undefined} />
            <div class="toolbar save-bar">
              <button type="submit" class="button-primary" disabled={busy || !dirty}>保存任务与模型设置</button>
              <span class="muted">关闭保留本页输入；保存后在下次运行时生效。</span>
            </div>
          </DialogDisclosure>
          <div class="form-actions save-bar">
            <button id="automationSave" type="submit" class="button-primary" disabled={busy || !dirty}>保存任务与模型设置</button>
            <span id="automationDirty" class={dirty ? 'dirty-indicator' : 'muted'} role="status">
              {dirty ? '有未保存的修改；保存后才能运行。' : '当前配置已同步'}
            </span>
          </div>
        </fieldset>
      </form>
    </details>
    </section>
    </div>
    {runId && <RunDetailCard key={runId} runId={runId} />}
  </div>;
}
