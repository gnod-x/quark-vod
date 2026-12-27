import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { scrollToListStart } from '../../core/scroll';
import { date, bytes, number } from '../../core/format';
import { state, newRequestKey } from '../../core/model';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import ResponsiveTable from '../../components/ResponsiveTable';
import InlineNotice from '../../components/InlineNotice';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { Icon } from '../../components/Icons';
import { MoreActions } from '../../components/MoreActions';
import { taskError } from './types';

const phaseLabels: Record<string, string> = {
  inspect_source: '核对分享文件',
  prepare_target: '准备保存目录',
  submit_save: '提交保存',
  query_task: '查询保存进度',
  verify_target: '核对目标文件'
};

const outcomeLabels: Record<string, string> = {
  started: '已开始',
  accepted: '网盘已受理',
  saved: '已核对保存结果',
  failed: '未完成',
  unknown: '结果待确认'
};

interface Transfer {
  id: number | string;
  title: string;
  cat?: string;
  season?: number;
  episode?: number;
  variant?: string;
  status: string;
  file_size?: number;
  play_count?: number;
  updated_at?: string | number;
  audit?: { phase: string; outcome: string; at: number } | null;
  protected?: boolean;
  protection_reason?: string;
  manual_review?: boolean;
  recovery_available?: boolean;
  recovery_origin_id?: number;
}
interface RecoveryPreview {
  preview_id: string;
  revision: string;
  expires_at: number;
  summary: string;
  action: 'restart' | 'resume' | 'resume_recovery';
  candidate_id?: number;
  duplicate_risk: boolean;
}
interface TransferPage { items: Transfer[]; total: number; page: number; size: number }
interface Filters { status: string; query: string; page: number }
const presets = [['', '全部'], ['failed', '失败'], ['saving', '保存中'], ['done', '已保存']] as const;
const otherStatuses = ['cleaned', 'pending', 'searching', 'found'];

function TransferIdentity({ item }: { item: Transfer }) {
  const episode = item.season || item.episode
    ? `S${String(item.season || 0).padStart(2, '0')}E${String(item.episode || 0).padStart(2, '0')}`
    : '';
  return <div class="transfer-identity">
    <strong title={item.title}>{item.title}</strong>
    <small>{[item.cat, episode, item.variant || '标准版'].filter(Boolean).join(' · ')}</small>
    <span class="transfer-meta">
      <span>{episode || item.cat || '未分类'}</span>
      <span>{item.file_size ? bytes(item.file_size) : '大小未报告'}</span>
      <time>{date(item.updated_at)}</time>
    </span>
  </div>;
}

const scopes = (item: Transfer) => [item.cat || '未报告分类', `S${String(item.season || 0).padStart(2, '0')} E${String(item.episode || 0).padStart(2, '0')}`, item.variant || '标准版'].join(' · ');
export default function TransfersPage() {
  const { request } = usePageScope();
  const [query, setQuery] = useState('');
  const [filters, setFilters] = useState<Filters>({ status: '', query: '', page: 1 });
  const [data, setData] = useState<TransferPage | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [message, setMessage] = useState('');
  const [failed, setFailed] = useState(false);
  const mounted = useRef(true);
  const filterRef = useRef(filters);
  const scrollRequested = useRef<string | null>(null);
  const scrollReady = useRef(false);
  const loadGeneration = useRef(0);
  const filterKey = (value: Filters) => JSON.stringify(value);
  filterRef.current = filters;
  const applyFilters = (next: Filters) => {
    scrollRequested.current = filterKey(next);
    scrollReady.current = false;
    setFilters(next);
  };
  useLayoutEffect(() => {
    if (!data || !scrollReady.current || scrollRequested.current !== filterKey(filters) || data.page !== filters.page) return;
    scrollRequested.current = null;
    scrollReady.current = false;
    scrollToListStart(document.getElementById('transfers')?.closest<HTMLElement>('.table-wrap') || null,
      document.querySelector('.transfer-toolbar'));
  }, [data, filters]);
  const load = useCallback(async (current: Filters, allowScroll = false) => {
    const generation = ++loadGeneration.current;
    setLoading(true);
    try {
      const result = await request<TransferPage>('/api/admin/transfers?' + new URLSearchParams({ status: current.status, q: current.query, page: String(current.page), size: '30' }), { sequenceKey: 'transfers' });
      if (!mounted.current || generation !== loadGeneration.current) return;
      if (allowScroll && scrollRequested.current === filterKey(current)) {
        scrollReady.current = true;
      }
      setData(result); setFailed(false);
    } catch (error) {
      if (!mounted.current || generation !== loadGeneration.current) return;
      if (allowScroll && scrollRequested.current === filterKey(current)) {
        scrollRequested.current = null;
        scrollReady.current = false;
      }
      const text = taskError(error); if (text && mounted.current) { setMessage(text); setFailed(true); }
    }
    finally { if (mounted.current && generation === loadGeneration.current) setLoading(false); }
  }, [request]);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => { void load(filters, true); }, [filters, load]);
  async function recover(item: Transfer) {
    if (busyId || item.manual_review) return;
    setBusyId(String(item.id)); setFailed(false);
    try {
      const originId = item.recovery_origin_id ?? item.id;
      const path = '/api/admin/transfer/' + encodeURIComponent(originId) + '/recovery';
      const preview = await request<RecoveryPreview>(path, { sequenceKey: 'transfer-recovery' });
      if (!mounted.current) return;
      const accepted = await confirmDialog({
        title: preview.duplicate_risk ? '保留旧任务并重新转存？' : '接续已有转存任务？',
        body: preview.summary,
        details: [
          { label: '作品', value: item.title },
          { label: '原任务 ID', value: String(originId) },
          { label: '季集与版本', value: scopes(item) },
          ...(preview.candidate_id ? [{ label: '恢复任务 ID', value: String(preview.candidate_id) }] : []),
        ],
        confirmText: preview.duplicate_risk ? '接受重复文件风险并转存' : '接续原任务',
        tone: preview.duplicate_risk ? 'danger' : 'normal',
      });
      if (!accepted || !mounted.current) return;
      if (Date.now() >= preview.expires_at * 1000) {
        setMessage('核验已过期，请重新核验。'); setFailed(true); return;
      }
      const result = await request<{ transfer_id: number; preserved_transfer_id?: number }>(path, {
        method: 'POST', sequenceKey: 'transfer-recovery', body: JSON.stringify({
          preview_id: preview.preview_id, revision: preview.revision,
          idempotency_key: newRequestKey(), accept_duplicate_risk: true,
        }),
      });
      if (!mounted.current) return;
      setMessage(`转存 #${result.transfer_id} 已核验并接续播放。` + (result.preserved_transfer_id ? ` 原任务 #${result.preserved_transfer_id} 继续保留，未自动删除云文件。` : ''));
      setFailed(false);
      await load(filterRef.current);
    } catch (error) {
      const text = taskError(error);
      if (text && mounted.current) { setMessage(text); setFailed(true); }
    } finally { if (mounted.current) setBusyId(null); }
  }
  async function action(item: Transfer, kind: 'preheat' | 'pin' | 'reset' | 'force') {
    if (busyId || (item.manual_review && kind !== 'pin')) return;
    const force = kind === 'force';
    if (kind === 'reset' || force) {
if (!await confirmDialog({ title: force ? '核查并强制重置这条转存？' : '重置这条转存记录？', body: force ? '服务端会核对播放与保护状态，核查并清理此任务的精确云端槽位后恢复待处理入口。正在播放、共享引用或结果不明时会拒绝；不会清理回收站。' : '服务端会先检查保护与保存状态，将此精确记录恢复为待处理。此操作不承诺撤销已完成的云端写入。', details: [{ label: '作品',
        value: item.title }, { label: '任务 ID', value: String(item.id) }, { label: '季集与版本', value: scopes(item) }, { label: '当前状态', value: state(item.status) }, { label: '保护', value: item.protection_reason || (item.protected ? '已受保护，服务端可能拒绝' : '执行前由服务端重新核验') }],
        confirmText: force ? '核查并强制重置' : '核验并重置记录', tone: force ? 'danger' : 'normal' })) return;
    }
    if (!mounted.current) return;
    setBusyId(String(item.id)); setFailed(false);
    try {
      if (kind === 'preheat') {
        await request<unknown>('/preheat', {
          method: 'POST',
          sequenceKey: 'transfer-action',
          body: JSON.stringify({
            cat: item.cat || '', t: item.title, s: item.season ?? 0, e: item.episode ?? 0, variant: item.variant || '',
          }),
        });
        notify('“' + item.title + '”预热已提交。', 'success');
      } else if (kind === 'pin') {
        await request<unknown>('/api/admin/lifecycle', { method: 'POST', sequenceKey: 'transfer-action', body: JSON.stringify({ action: 'pin', cat: item.cat, title: item.title }) });
        notify('“' + item.title + '”已手动置顶。', 'success');
      } else {
        await request<unknown>('/api/admin/transfer/' + encodeURIComponent(item.id) + (force ? '?force=1' : ''), { method: 'DELETE', sequenceKey: 'transfer-action' });
        notify('转存 #' + item.id + (force ? ' 核查与重置已完成。' : ' 已重置。'), 'success');
        await load(filterRef.current);
      }
      if (mounted.current) setMessage('');
    } catch (error) { const text = taskError(error); if (text && mounted.current) { setMessage('“' + item.title + '” · 转存 #' + item.id + '：' + text + ' 请先核实当前记录，勿假定远端写入已撤销。'); setFailed(true); } }
    finally { if (mounted.current) setBusyId(null); }
  }
  function preheatButton(item: Transfer) {
    return <button type="button" class="button-ghost" disabled={busyId !== null || item.manual_review}
      onClick={() => void action(item, 'preheat')}>预热</button>;
  }
  const columns = [
    { key: 'title', label: '作品与季集', render: (item: Transfer) => <TransferIdentity item={item} /> },
    { key: 'status', label: '状态', render: (item: Transfer) => <div class="transfer-state">
      <span class={'chip ' + item.status}>{state(item.status)}</span>
      {item.protected && <small>受保护</small>}
      {item.manual_review && <small class="review-required">需人工核验</small>}
    </div> },
    { key: 'size', label: '文件大小', render: (item: Transfer) => item.file_size ? bytes(item.file_size) : '未报告' },
    { key: 'updated', label: '更新时间', render: (item: Transfer) => date(item.updated_at) },
    { key: 'actions', label: '操作', render: (item: Transfer) => <div class="row-actions">
      {!item.manual_review && item.recovery_available
        ? <button type="button" class="button-secondary recovery-action"
            disabled={busyId !== null} onClick={() => void recover(item)}>
            {busyId === String(item.id) ? '核验中…' : '核验并恢复'}
          </button>
        : preheatButton(item)}
      <DialogDisclosure id={`transferDetail-${item.id}`} title={`转存 #${item.id} · ${item.title}`}
        className="transfer-details" label="详情">
        <dl class="structured-report">
          <div><dt>任务 ID</dt><dd>#{item.id}</dd></div>
          <div><dt>完整片名</dt><dd>{item.title}</dd></div>
          <div><dt>季集与版本</dt><dd>{scopes(item)}</dd></div>
          <div><dt>文件大小</dt><dd>{item.file_size ? bytes(item.file_size) : '未报告'}</dd></div>
          <div><dt>更新时间</dt><dd>{date(item.updated_at)}</dd></div>
          <div><dt>播放次数</dt><dd>{number(item.play_count || 0, 0)}</dd></div>
          <div><dt>保护</dt><dd>{item.protection_reason || (item.protected ? '执行前复核' : '服务端执行前核验')}</dd></div>
          <div><dt>最近记录</dt><dd>{item.audit
            ? `${phaseLabels[item.audit.phase] || '核验'} · ${outcomeLabels[item.audit.outcome] || '待确认'}`
            : '暂无可用的阶段记录'}</dd></div>
          {item.audit && <div><dt>记录时间</dt><dd>{date(item.audit.at)}</dd></div>}
          {item.manual_review
            ? <div><dt>处理建议</dt><dd>缺少保存开始时间，请人工核对原网盘的任务和文件。核实前已暂停预热和重置。</dd></div>
            : item.recovery_available
              ? <div><dt>处理建议</dt><dd>先核验原任务，确认网盘结果后再决定是否恢复。请勿重复提交。</dd></div>
            : item.status === 'failed' && <div><dt>处理建议</dt><dd>检查片源是否可读、网盘是否可用，再重新预热。</dd></div>}
          {item.recovery_origin_id && <div><dt>原任务</dt><dd>#{item.recovery_origin_id}</dd></div>}
        </dl>
      </DialogDisclosure>
      <MoreActions label={`转存 #${item.id} 的更多操作`}>
        {!item.manual_review && item.recovery_available && preheatButton(item)}
        <button type="button" class="button-ghost" disabled={busyId !== null} onClick={() => void action(item, 'pin')}>置顶</button>
        <button type="button" class="button-ghost" disabled={busyId !== null || item.manual_review}
          onClick={() => void action(item, 'reset')}>重置</button>
        <button type="button" class="button-danger" disabled={busyId !== null || item.manual_review}
          onClick={() => void action(item, 'force')}>核查并强制重置</button>
      </MoreActions>
    </div> },
  ];
  const loaded = data?.items || [];
  const ready = loaded.filter(item => ['done', 'ready'].includes(item.status)).length;
  const processing = loaded.filter(item => ['pending', 'queued', 'searching', 'found', 'saving', 'preparing'].includes(item.status)).length;
  const attention = loaded.filter(item => ['failed', 'unknown', 'no_source'].includes(item.status) || item.recovery_available || item.manual_review).length;
  const page = data?.page || filters.page;
  const size = data?.size || 30;
  const total = data?.total || 0;
  const selectedOther = otherStatuses.includes(filters.status) ? filters.status : '';
  function filterByStatus(status: string) {
    applyFilters({ status, query: query.trim(), page: 1 });
  }

  return <div class="stack transfers-page">
    <div class="page-heading">
      <h1>转存任务</h1>
      <button type="button" class="button-secondary" disabled={loading} onClick={() => void load(filters)}>
        <Icon name="refresh" />刷新任务
      </button>
    </div>
    <dl class="metrics-strip automation-kpis" aria-label="转存状态总览">
      <div><dt>筛选总数</dt><dd>{data ? number(total, 0) : '—'}</dd></div>
      <div><dt>本页就绪</dt><dd>{data ? ready : '—'}</dd></div>
      <div><dt>本页处理中</dt><dd>{data ? processing : '—'}</dd></div>
      <div class={attention ? 'needs-attention' : ''}><dt>本页需核验</dt><dd>{data ? attention : '—'}</dd></div>
    </dl>
    {message && <InlineNotice message={message} tone={failed ? 'error' : undefined} />}
    <section class="transfer-panel" aria-label="转存记录">
      <div class="transfer-toolbar list-filter-bar">
        <div id="transferStatusFilters" role="group" aria-label="任务状态">
          {presets.map(([value, title]) =>
            <button key={value} type="button" data-status={value} aria-pressed={filters.status === value}
              onClick={() => filterByStatus(value)}>{title}</button>)}
          <select id="taskStatus" aria-label="其他任务状态" value={selectedOther}
            onChange={event => filterByStatus(event.currentTarget.value)}>
            <option value="" disabled>其他</option>
            {otherStatuses.map(value => <option key={value} value={value}>{state(value)}</option>)}
          </select>
        </div>
        <form id="transferFilters" role="search" aria-label="按片名筛选" onSubmit={event => {
          event.preventDefault();
          filterByStatus(filters.status);
        }}>
          <input id="taskQuery" type="search" aria-label="片名" placeholder="输入片名"
            value={query} onInput={event => setQuery(event.currentTarget.value)} />
          <button type="submit" class="button-secondary" disabled={loading}>
            <Icon name="search" />筛选任务
          </button>
        </form>
      </div>
      <ResponsiveTable id="transfers" rowClass={() => 'transfer-record'} columns={columns} rows={loaded}
        rowKey={item => String(item.id)} loading={loading && !data} empty="当前筛选下没有任务，试试其他状态或片名。" />
      <div class="toolbar pager" aria-label="记录分页">
        <button id="prevPage" type="button" class="button-secondary" disabled={loading || page <= 1}
          onClick={() => applyFilters({ ...filters, page: page - 1 })}>上一页</button>
        <span id="pageInfo">
          {total ? `共 ${number(total, 0)} 条 · 第 ${page} / ${Math.max(1, Math.ceil(total / size))} 页` : '共 0 条任务'}
        </span>
        <button id="nextPage" type="button" class="button-secondary" disabled={loading || page * size >= total}
          onClick={() => applyFilters({ ...filters, page: page + 1 })}>下一页</button>
      </div>
    </section>
  </div>;
}
