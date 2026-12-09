import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { featureStates } from '../../core/model';
import { navigate } from '../../state/router';
import ObiStrip from '../../components/ObiStrip';
import InlineNotice from '../../components/InlineNotice';
import { BusinessDialog } from '../../components/BusinessDialog';
import WorkScopeBar from './WorkScopeBar';
import OperationEditor from './OperationEditor';
import MemoryDisclosure from './MemoryDisclosure';
import SkipDisclosure from './SkipDisclosure';
import { emptyScope, errorText, scopeNames, type Feature, type Operation, type ScopeKind } from './types';

const domains: Record<string, string> = { subtitles: '字幕处理', metadata: '元数据与身份', people: '演职员', playback: '播放规则', audit: '巡检与保护', cinema: '影视点播', tasks: '任务与集成', storage: '空间与保护', settings: '设置与诊断' };
type Mode = 'work' | 'global' | 'all';
export function featureInMode(feature: Feature, mode: Mode): boolean {
  if (mode === 'all') return true;
  if (mode === 'global') return Boolean(feature.operations?.some(op => op.scopes?.includes('global')));
  return Boolean(feature.operations?.some(op => (op.scopes || ['work']).some(scope => scope !== 'global')) || !feature.operations?.length && feature.scope === 'work');
}
const fact = (value: boolean | undefined, yes: string, no: string) => value === true ? yes : value === false ? no : '未报告';
export default function EnhancePage() {
  const { request } = usePageScope();
  const [features, setFeatures] = useState<Feature[]>([]);
  const [selected, setSelected] = useState('');
  const [featureOpen, setFeatureOpen] = useState(false);
  const [mode, setMode] = useState<Mode>('all');
  const [status, setStatus] = useState('all');
  const [domain, setDomain] = useState('all');
  const [query, setQuery] = useState('');
  const [scope, setScope] = useState(emptyScope);
  const [operation, setOperation] = useState<Operation | null>(null);
  const [operationGeneration, setOperationGeneration] = useState(0);
  const [kind, setKind] = useState<ScopeKind>('work');
  const [message, setMessage] = useState('正在读取实际能力与配置状态…');
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const dialogOrigin = useRef<HTMLElement | null>(null);
  async function load() {
    setBusy(true); setFailed(false);
    try {
      const data = await request<{ features: Feature[] }>('/api/admin/workbench/features', { sequenceKey: 'features' });
      setFeatures(data.features || []); setOperation(null);
      setMessage(`已读取 ${data.features?.length || 0} 项能力。能力目录与真实设备验证分别呈现。`);
    } catch (error) { const text = errorText(error); if (text) { setMessage(text); setFailed(true); } }
    finally { setBusy(false); }
  }
  useEffect(() => { void load(); }, [request]);
  const shown = useMemo(() => features.filter(feature => {
    const searchable = [feature.title, feature.id, feature.reason, domains[feature.domain || ''], ...(feature.operations || []).map(op => op.title)].join(' ').toLowerCase();
    return featureInMode(feature, mode) && (status === 'all' || feature.status === status) && (domain === 'all' || feature.domain === domain) && (!query.trim() || searchable.includes(query.trim().toLowerCase()));
  }), [features, mode, status, domain, query]);
  const feature = features.find(feature => feature.id === selected);
  const filterChange = (callback: () => void) => { callback(); setOperation(null); setSelected(''); setFeatureOpen(false); };
  function choose(feature: Feature) {
    dialogOrigin.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (selected !== feature.id) setOperation(null);
    setSelected(feature.id); setFeatureOpen(true);
  }
  return <div class="stack enhance-page">
    <div class="page-heading"><div><h1>作品维护</h1><p>选择已登记范围，核对只读预检后，再提交受保护的单次维护。</p></div><button id="featureReload" type="button" class="button-secondary" disabled={busy} onClick={() => void load()}>重新读取能力</button></div>
    <div id="featureMessage" class={failed ? 'error' : ''}><InlineNotice message={message} tone={failed ? 'error' : undefined} /></div>
    <ol id="maintenanceSteps" class="maintenance-steps" aria-label="维护工作流">
      <li data-step="select" aria-current={!scope.work && mode !== 'global' ? 'step' : undefined}>
        <span class="step-number" aria-hidden="true">1</span><span>选择作品范围</span>
      </li>
      <li data-step="preview" aria-current={!operation && (scope.work || mode === 'global') ? 'step' : undefined}>
        <span class="step-number" aria-hidden="true">2</span><span>选择维护能力</span>
      </li>
      <li data-step="execute" aria-current={operation ? 'step' : undefined}>
        <span class="step-number" aria-hidden="true">3</span><span>冻结预检与执行</span>
      </li>
    </ol>
<div id="maintenanceModes" class="pill-list" aria-label="维护范围快捷筛选">{([['work', '单作品维护'], ['global', '全库维护'], ['all', '全部 28 项']] as const).map(([value, title]) => <button key={value} type="button" class="pill" aria-pressed={mode === value} onClick={
      () => filterChange(() => setMode(value))}>{title}</button>)}</div>
    <WorkScopeBar value={scope} onChange={setScope} collapsed={operation ? kind === 'global' : mode === 'global'} />
    <div class="feature-workspace">
      <section class="surface section feature-catalog" aria-labelledby="featureCatalogTitle"><div class="section-head"><div><h2 id="featureCatalogTitle">维护能力</h2><p>按能力分类选择，状态来自服务端实际检测。</p></div></div>
<div class="feature-filter-bar list-filter-bar">
<div class="form-grid feature-filters"><label class="field">维护模式<select id="featureMode" value={mode} onChange={event => filterChange(() => setMode(event.currentTarget.value as Mode))}><option value="work">单作品维护</option><option value="global">全库维护</option>
          <option value="all">全部能力</option></select></label><label class="field">能力分类<select id="featureDomain" value={domain} onChange={event => filterChange(() => setDomain(event.currentTarget.value))}><option value="all">全部分类</option>{
          Object.entries(domains).map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></label><label class="field">当前状态<select id="featureFilter" value={status} onChange={event => filterChange(() => setStatus(event.currentTarget.value))}>
          <option value="all">全部状态</option>{Object.entries(featureStates).map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></label><label class="field">查找能力<input id="featureSearch" type="search" value={query} onInput={
          event => filterChange(() => setQuery(event.currentTarget.value))} /></label></div>
        <p id="featureListCount" class="muted">显示 {shown.length} / {features.length} 项 · 选择一项查看详情</p>
        </div>
<div id="featureList" class="feature-list" aria-busy={busy}>
          {[...new Set(shown.map(item => item.domain || 'other'))].map(group => <section class="feature-group" key={group}>
            <h3>{domains[group] || '系统能力'}<span class="muted">{shown.filter(item => (item.domain || 'other') === group).length}</span></h3>
            <div class="feature-grid">{shown.filter(item => (item.domain || 'other') === group).map(item =>
              <button key={item.id} class="feature feature-entry" data-feature={item.id} type="button"
                aria-label={item.title} title={item.title + ' · ' + (featureStates[item.status] || '状态待确认')} aria-pressed={selected === item.id} onClick={() => choose(item)}>
                <span class="feature-entry-title">{item.title}</span>
                <span class={'chip ' + item.status}>{featureStates[item.status] || '状态待确认'}</span>
              </button>)}
            </div>
          </section>)}
          {!busy && !shown.length && <p class="empty-state">没有匹配能力。请调整范围、分类或关键词。</p>}
        </div>
      </section>
      {feature && <BusinessDialog id="featureDialog" titleId="selectedFeatureTitle" title={feature.title}
        closeId="featureDialogClose" returnFocus={dialogOrigin.current} open={featureOpen}
        onClose={() => setFeatureOpen(false)}>
      <section id="operationPanel" class="feature-detail">
{feature && <><div class="section-head"><span id="selectedFeatureStatus" class={'chip ' + feature.status}>{featureStates[feature.status] || '状态待确认'}</span></div><p id="selectedFeatureSummary">{
          feature.reason || feature.description || '实际修改以本次只读预检结果为准。'}</p>
<div id="selectedFeatureVerification"><ObiStrip items={[{ label: '代码支持', value: fact(feature.available, '已支持', '不支持') }, { label: '依赖配置', value: fact(feature.configured, '已配置', '待配置') }, { label: '当前开启', value: fact(feature.enabled, '已开启',
            '已关闭') }, { label: '最近验证', value: feature.last_verified || '尚无端到端验证记录' }]} /></div>
<p id="selectedFeatureDependencies" class="muted">{feature.dependencies?.length ? '依赖：' + feature.dependencies.map(item => typeof item === 'string' ? item : item.title).join(' · ') : '无额外集成依赖'}</p><p id="selectedFeatureNote" class="muted">{
            feature.verification || '能力目录不会代替真实设备验证。'}</p>
<div id="featureOperations" class="stack">{feature.operations?.map(op => <div key={op.id} class="feature-operation"><button type="button" class="button-secondary" disabled={!op.preview || feature.status === 'retired'} title={
            op.reason || undefined} onClick={() => { setOperationGeneration(value => value + 1); setOperation(op); setKind((op.scopes || ['work'])[0] || 'work'); }}>{op.title || op.id}</button><small class="muted">适用范围：{
            (op.scopes || ['work']).map(value => scopeNames[value]).join(' · ')}</small></div>)}{feature.links?.map((link, index) => { const href = typeof link === 'string' ? link : link.href || link.url;
            const title = typeof link === 'string' ? '打开相关页面' : link.title || link.label || '打开设置'; return href?.startsWith('#') ? <button key={index} type="button" class="button-secondary feature-link" onClick={() => void navigate(href)}>{title}</button>
            : href && (/^https?:\/\//.test(href) || /^\/(?!\/)/.test(href)) ? <a key={index} class="feature-link" href={href} target="_blank" rel="noopener noreferrer">{title}</a> : null; })}</div>
          {operation && <OperationEditor key={operation.id + '-' + operationGeneration} operation={operation} scope={scope} kind={kind} onKind={setKind} onScope={setScope} onClose={() => setOperation(null)} />}
        </>}
      </section>
      </BusinessDialog>}
    </div>
    <div class="maintenance-disclosures stack"><MemoryDisclosure /><SkipDisclosure work={scope.work} /></div>
  </div>;
}
