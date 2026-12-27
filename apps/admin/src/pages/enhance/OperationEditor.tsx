import { useEffect, useRef, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { newRequestKey } from '../../core/model';
import { navigate } from '../../state/router';
import { notify } from '../../state/feedback';
import { confirmDialog } from '../../state/dialog';
import ObiStrip from '../../components/ObiStrip';
import ReportViewer from '../../components/ReportViewer';
import InlineNotice from '../../components/InlineNotice';
import { errorText, parameterFields, registeredScope, scopeNames, scopeSummary, secondsRemaining, type Operation, type ParameterValue, type Preview, type ScopeKind, type ScopeState } from './types';

const destructiveOperations = new Set(['metadata_orphan_cleanup', 'people_orphan_entities', 'people_orphan_images', 'people_governance']);
const labels: Record<string, string> = { max_items: '本次最多处理数量', limit: '本次条目上限', start_index: '起始位置（从 0 计）', mal_id: 'MyAnimeList 番号（人工核对本季）', intro_start: '片头开始（秒）', intro_end: '片头结束（秒）', outro_duration: '片尾时长（秒）', person_id: '演员范围', revision: '规则版本' };
interface Props { operation: Operation; scope: ScopeState; kind: ScopeKind; onKind: (kind: ScopeKind) => void; onScope: (scope: ScopeState) => void; onClose: () => void }
interface Frozen { data: Preview; generation: number; key: string; summary: string }
export default function OperationEditor({ operation, scope, kind, onKind, onScope, onClose }: Props) {
  const { request } = usePageScope();
  const fields = parameterFields(operation);
  const initial = Object.fromEntries(fields.map(field => [field.name, field.default ?? (field.type === 'boolean' ? false : '')]));
  const [parameters, setParameters] = useState<Record<string, ParameterValue>>(initial);
  const [revisionReady, setRevisionReady] = useState(!fields.some(field => field.name === 'revision'));
  const [frozen, setFrozen] = useState<Frozen | null>(null);
  const [consent, setConsent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [posting, setPosting] = useState(false);
  const [message, setMessage] = useState('');
  const [now, setNow] = useState(Date.now());
  const [people, setPeople] = useState<Array<{ id: string; name: string }>>([]);
  const generation = useRef(0);
  const active = useRef(true);
  const frozenRef = useRef<Frozen | null>(null);
  frozenRef.current = frozen;
  const signature = JSON.stringify([operation.id, kind, scope.work?.key, scope.season, scope.episode, parameters]);
  const previousSignature = useRef(signature);
  if (previousSignature.current !== signature) {
    previousSignature.current = signature;
    generation.current++;
    frozenRef.current = null;
  }
  useEffect(() => { setFrozen(null); setConsent(false); }, [signature]);
  const scopeIdentity = JSON.stringify([kind, scope.work?.key, scope.season, scope.episode]);
  useEffect(() => {
    setPeople([]);
    setParameters(current => current.person_id ? { ...current, person_id: '' } : current);
  }, [scopeIdentity]);
  useEffect(() => {
    active.current = true;
    return () => { active.current = false; generation.current++; };
  }, []);
  useEffect(() => {
    if (!fields.some(field => field.name === 'revision')) return;
    void request<{ revision: string | number }>('/api/admin/workbench/skip-rules', { sequenceKey: 'skip-revision' }).then(data => {
      setParameters(value => ({ ...value, revision: data.revision })); setRevisionReady(true);
    }).catch(error => { const message = errorText(error); if (message) setMessage(message + ' 请重新选择操作读取规则版本。'); });
  }, [operation.id, request]);
  useEffect(() => {
    if (!frozen) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [frozen]);
  const remaining = frozen ? secondsRemaining(frozen.data.expires_at, now) : null;
  const expired = remaining === 0;
  const validFrozen = frozen && frozen.generation === generation.current ? frozen : null;
  let scopeError = '';
  try { registeredScope(kind, scope, operation.scopes || ['work']); } catch (error) { scopeError = errorText(error) || ''; }
  function changeParameter(name: string, value: ParameterValue) {
    generation.current++;
    frozenRef.current = null;
    setFrozen(null); setConsent(false);
    if (name !== 'person_id') setPeople([]);
    setParameters(current => ({ ...current, ...(name !== 'person_id' && current.person_id ? { person_id: '' } : {}), [name]: value }));
    setMessage('范围或参数已变化，请重新生成只读预检。');
  }
  async function preview() {
    setFrozen(null); frozenRef.current = null; setConsent(false);
    const current = ++generation.current;
    setBusy(true); setMessage('正在只读检查登记范围、保护与实际差异…');
    try {
      const payload: Record<string, ParameterValue> = {};
      for (const field of fields) {
        const value = parameters[field.name];
        if ((value === '' || value === undefined) && !field.required && field.type !== 'boolean') continue;
        if (value === undefined || typeof value === 'number' && !Number.isFinite(value)) throw Error('请核对操作参数中的数字。');
        payload[field.name] = value;
      }
      const data = await request<Preview>('/api/admin/workbench/preview', { method: 'POST', sequenceKey: 'preview', body: JSON.stringify({ operation_id: operation.id, scope: registeredScope(kind, scope, operation.scopes || ['work']), parameters: payload }) });
      if (current !== generation.current || !active.current) return;
      const candidateMap = new Map<string, string>();
      for (const change of data.changes || []) if (change.person_id) candidateMap.set(String(change.person_id), change.name || '演员');
      if (candidateMap.size && !parameters.person_id) setPeople([...candidateMap].map(([id, name]) => ({ id, name })));
      const result = { data, generation: current, key: newRequestKey(), summary: scopeSummary(kind, scope) };
      frozenRef.current = result; setFrozen(result); setMessage('');
    } catch (error) { const message = errorText(error); if (message && current === generation.current) setMessage(message); }
    finally { if (current === generation.current) setBusy(false); else if (active.current) setBusy(false); }
  }
  async function execute() {
    const target = frozenRef.current;
    if (!target || !consent || target.generation !== generation.current || secondsRemaining(target.data.expires_at) === 0 || busy) return;
    if (destructiveOperations.has(operation.id)) {
      const accepted = await confirmDialog({
        title: '执行“' + operation.title + '”？',
        body: '只处理本次预检冻结的候选。执行前会重新核验引用与保护；已经完成的删除或治理不会自动回滚。',
        details: [{ label: '操作', value: operation.title }, { label: '冻结范围', value: target.summary }],
        confirmText: '执行冻结清单', tone: 'danger',
      });
      if (!accepted || !active.current || frozenRef.current !== target || target.generation !== generation.current || secondsRemaining(target.data.expires_at) === 0) return;
    }
    setBusy(true); setPosting(true);
    try {
      const settings = await request<{ revision: number }>('/api/admin/automation', { sequenceKey: 'run-revision' });
      if (!active.current || frozenRef.current !== target || target.generation !== generation.current || secondsRemaining(target.data.expires_at) === 0) return;
      const result = await request<{ run_id: string }>('/api/admin/workbench/run', { method: 'POST', sequenceKey: 'execute', body: JSON.stringify({ preview_id: target.data.preview_id, revision: settings.revision, idempotency_key: target.key }) });
      if (!active.current) return;
      frozenRef.current = null; setFrozen(null); setConsent(false);
      notify('维护任务已排队，关闭页面不会中止服务端任务。', 'success');
      await navigate('#tasks/' + encodeURIComponent(result.run_id));
    } catch (error) { const message = errorText(error); if (message) setMessage(message + ' 请先核对任务中心是否已排队，再决定重试。'); }
    finally { if (active.current) { setBusy(false); setPosting(false); } }
  }
  return <section id="operationEditor" class="operation-editor">
    <div class="section-head"><h3 id="operationTitle">{operation.title}</h3><button id="operationClose" type="button" class="button-secondary" onClick={onClose}>返回能力详情</button></div>
    <p id="operationScope" class="muted">{scopeSummary(kind, scope)}</p>
    <form id="operationForm" onSubmit={event => { event.preventDefault(); void preview(); }}>
      <fieldset disabled={posting} class="plain-fieldset"><div id="operationParameters" class="form-grid">
        <label class="field">维护范围<select id="operationScopeType" value={kind} onChange={event => onKind(event.currentTarget.value as ScopeKind)}>{(operation.scopes || ['work']).map(value => <option key={value} value={value}>{scopeNames[value]}</option>)}</select></label>
{(kind === 'season' || kind === 'episode') && <label class="field">登记季号<select aria-label="操作登记季号" value={scope.season} onChange={event => onScope({ ...scope, season: event.currentTarget.value, episode: '' })}>{
          [...scope.seasons.keys()].map(season => <option value={season} key={season}>第 {season} 季</option>)}</select></label>}
{kind === 'episode' && <label class="field">登记集号<select aria-label="操作登记集号" value={scope.episode} onChange={event => onScope({ ...scope, episode: event.currentTarget.value })}><option value="">请选择具体集数</option>{
          (scope.seasons.get(Number(scope.season)) || []).map(episode => <option value={episode} key={episode}>第 {episode} 集</option>)}</select></label>}
        {fields.map(field => {
          const options = field.options || field.enum;
          const current = parameters[field.name] ?? '';
          if (field.name === 'revision') return <input key={field.name} name="revision" type="hidden" value={String(current)} />;
          const numeric = field.type === 'number' || field.type === 'integer';
          return <label class={field.type === 'boolean' ? 'check' : 'field'} key={field.name}>{field.title || field.label || labels[field.name] || field.name}
{field.name === 'person_id' ? <select name={field.name} value={String(current)} onChange={event => changeParameter(field.name, event.currentTarget.value)}><option value="">全部预检候选</option>{people.map(person => <option key={person.id}
              value={person.id}>{person.name} · {person.id}</option>)}</select>
: options ? <select name={field.name} required={field.required} value={String(current)} onChange={event => changeParameter(field.name, event.currentTarget.value)}>{options.map(option => {
                const value = typeof option === 'object' ? option.value : option; return <option key={String(value)} value={String(value)}>{typeof option === 'object' ? option.label : String(option)}</option>; })}</select>
                : field.type === 'boolean' ? <input name={field.name} type="checkbox" checked={Boolean(current)} onChange={event => changeParameter(field.name, event.currentTarget.checked)} />
: <input name={field.name} type={numeric ? 'number' : 'text'} step={field.type === 'number' ? 'any' : numeric ? '1' : undefined} required={field.required} min={field.min ?? field.minimum} max={field.max ?? field.maximum}
                    value={String(current)} onInput={event => changeParameter(field.name, numeric && event.currentTarget.value !== '' ? Number(event.currentTarget.value) : event.currentTarget.value)} />}
          </label>;
        })}
      </div><button id="operationPreview" type="submit" class={validFrozen ? 'button-secondary' : 'button-primary'} disabled={busy || Boolean(scopeError) || !revisionReady} title={scopeError || undefined}>生成只读预检</button></fieldset>
    </form>
    {scopeError && <InlineNotice message={scopeError} tone="warning" />}
    {message && <InlineNotice message={message} />}
{people.length > 0 && <fieldset id="peopleSelection" class="people-selection"><legend>按单人重新预检</legend><p class="muted">仅使用服务端预检返回的身份。改变演员会作废旧预检。</p>{[{ id: '', name: '全部预检候选' }, ...people].map(person => <label key={person.id} class="check">
      <input type="radio" name="preview-person-selection" data-person-id={person.id} checked={String(parameters.person_id || '') === person.id} onChange={() => changeParameter('person_id', person.id)} />{person.name}{person.id ? ` · ${person.id}` : ''}</label>)}
      <button type="button" class="button-secondary" disabled={busy} onClick={() => void preview()}>按所选演员重新预检</button></fieldset>}
    <div id="previewResult" data-state={validFrozen ? expired ? 'expired' : 'ready' : undefined} aria-live="polite">
{validFrozen && <><h3>预检结果</h3><ObiStrip items={[{ label: '维护操作', value: operation.title }, { label: '冻结范围', value: validFrozen.summary }, { label: '执行条件', value: validFrozen.data.executable ? '可执行 · 需核对确认' : '不可执行' }, { label: '有效期',
        value: expired ? '预检已到期' : remaining == null ? '由服务端校验' : `${String(Math.floor(remaining / 60)).padStart(2, '0')}:${String(remaining % 60).padStart(2, '0')}` }]} />
        <p class={expired ? 'preview-countdown preview-expired' : 'preview-countdown'}>{expired ? '预检已到期。请重新生成预检，再核对并确认执行。' : '执行前仍会核验文件、身份与保护。范围或参数变化后须重新预检。'}</p>
        <ReportViewer value={{ summary: validFrozen.data.summary, changes: validFrozen.data.changes || [], warnings: validFrozen.data.warnings || [] }} />
{validFrozen.data.executable ? <div class="preview-confirm"><label class="check"><input type="checkbox" checked={!expired && consent} disabled={expired || busy} onChange={event => setConsent(event.currentTarget.checked)} />我已核对作品范围、差异与警告，确认执行此次操作</label>
<button type="button" class={destructiveOperations.has(operation.id) ? 'button-danger' : 'button'} disabled={!consent || expired || busy} aria-busy={busy} onClick={() => void execute()}>确认执行</button></div>
            : <InlineNotice message="当前预检不可执行，请依据报告中的原因调整配置或范围。" tone="warning" />}
      </>}
    </div>
  </section>;
}
