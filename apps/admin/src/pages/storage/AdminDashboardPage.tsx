import { useEffect, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { operationNames } from '../../core/model';
import { navigate } from '../../state/router';
import { adminAttentionCount, launcherOpenRequested } from '../../state/workspace';
import { Icon } from '../../components/Icons';
import { LocalNotice, date, errorMessage, isAbort, number, state, type NoticeState } from '../settings/pageSupport';
import type { Run } from '../tasks/types';

interface OverviewResponse {
  capability?: {
    cookie_alive?: boolean;
    cookie_status?: string;
    openlist_writable?: boolean;
    openlist_write?: boolean;
    openlist_reason?: string;
    plugins?: { enabled_count?: number };
    search_enabled_nodes?: number;
    enabled_nodes?: number;
    search_nodes?: number;
  };
  stats?: {
    done?: number;
    playback_access_sessions?: number;
    plays?: number;
    failed?: number;
  };
  audit_summary?: Record<string, number>;
  recent_transfers?: Array<{
    id: number | string;
    title?: string;
    season?: number;
    episode?: number;
    status?: string;
    updated_at?: number | string;
  }>;
}

interface StagingSummaryResponse {
  items?: Array<{ id?: number; title: string; status?: string; year?: number; cat?: string }>;
  calendar?: Array<{ id?: number; title: string; season?: number; is_user_watching?: boolean }>;
  schedule?: {
    watching?: number;
    pending?: number;
    eligible?: number;
  };
}

interface RunsSummaryResponse {
  runs?: Run[];
}

const quietAuditStates = new Set([
  'ok', 'matched', 'done', 'verified', 'preserved', 'healthy', 'complete', 'completed',
]);

export default function AdminDashboardPage() {
  const { request } = usePageScope();
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [staging, setStaging] = useState<StagingSummaryResponse | null>(null);
  const [runs, setRuns] = useState<Run[]>([]);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<NoticeState>({ text: '' });

  async function load() {
    setBusy(true);
    try {
      const [ov, st, rn] = await Promise.all([
        request<OverviewResponse>('/api/admin/overview', { sequenceKey: 'admin-overview' }),
        request<StagingSummaryResponse>('/api/admin/staging', { sequenceKey: 'admin-staging' })
          .catch(() => ({ items: [], calendar: [] })),
        request<RunsSummaryResponse>('/api/admin/automation/runs', { sequenceKey: 'admin-runs' })
          .catch(() => ({ runs: [] })),
      ]);
      setOverview(ov);
      setStaging(st);
      setRuns(rn.runs || []);
      setNotice({ text: '' });
    } catch (error) {
      if (!isAbort(error)) setNotice({ text: errorMessage(error), tone: 'error' });
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    void load();
  }, []);

  const cap = overview?.capability || {};
  const openlistOk = cap.openlist_writable === true || cap.openlist_write === true;
  const cookieOk = cap.cookie_alive === true || cap.cookie_status === 'alive';
  const nodes = cap.plugins?.enabled_count ?? cap.search_enabled_nodes ?? cap.enabled_nodes ?? cap.search_nodes ?? 0;

  const auditAttention = Object.entries(overview?.audit_summary || {})
    .filter(([key]) => !quietAuditStates.has(key.toLowerCase()))
    .reduce((sum, [, val]) => sum + Number(val || 0), 0);

  const pendingTransfers = (overview?.recent_transfers || []).filter(item =>
    ['pending', 'searching', 'found', 'saving', 'failed', 'error', 'unknown']
      .includes(String(item.status || '').toLowerCase()));

  const capabilityAttention = Number(cap.cookie_alive === false) + Number(cap.openlist_writable === false && cap.openlist_write !== true);
  const attentionTotal = auditAttention + pendingTransfers.length + capabilityAttention;

  useEffect(() => {
    if (overview) adminAttentionCount.value = attentionTotal;
  }, [overview, attentionTotal]);

  const watchingCount = staging?.schedule?.watching ?? (staging?.calendar || []).length;
  const stagingPending = staging?.schedule?.pending ?? (staging?.items || []).length;

  const attentionRows: Array<{
    key: string;
    title: string;
    badge: string;
    tone: string;
    meta: string;
    cta: string;
    primary?: boolean;
    target: string;
  }> = [
    ...pendingTransfers.slice(0, 4).map(item => ({
      key: `tr-${item.id}`,
      title: `${item.title || '未命名作品'} 的转存需要核对`,
      badge: state(item.status),
      tone: item.status === 'failed' ? 'failed' : 'unknown',
      meta: [item.season ? `第 ${item.season} 季` : '', item.episode ? `第 ${item.episode} 集` : '', `记录 #${item.id}`]
        .filter(Boolean).join(' · '),
      cta: '核对原任务',
      primary: true,
      target: '#transfers',
    })),
    ...(auditAttention > 0 ? [{
      key: 'audit-review',
      title: `锁源巡检发现 ${auditAttention} 项身份或片源待确认`,
      badge: '待核实',
      tone: 'warning',
      meta: '核对分享目录和集数后再点播',
      cta: '查看详情',
      target: '#overview',
    }] : []),
    ...(staging?.items || []).slice(0, Math.max(0, 3 - pendingTransfers.length)).map((item, index) => ({
      key: `st-${item.id ?? index}`,
      title: `${item.title} 等待核验片源`,
      badge: state(item.status || 'staging'),
      tone: 'pending',
      meta: [item.cat || '待分类', item.year ? String(item.year) : '年份待确认'].join(' · '),
      cta: '查看待上架',
      target: '#staging',
    })),
  ];

  return <div id="adminDashboard" class="stack admin-dashboard">
    <header class="page-heading admin-dash-head">
      <div>
        <h1>今晚，让影片准备好</h1>
        <p class="quiet">把需要处理的事放在前面，其余工作可以随时查看。</p>
      </div>
      <div class="toolbar">
        <button type="button" class="button-secondary" disabled={busy} onClick={() => void load()}>
          <Icon name="refresh" class={busy ? 'is-spinning' : undefined} />刷新
        </button>
        <button id="adminAllFeaturesBtn" type="button" class="button-secondary"
          onClick={() => { launcherOpenRequested.value += 1; }}>
          全部功能
        </button>
      </div>
    </header>

    <LocalNotice id="adminDashboardNotice" value={notice} />

    <dl class="metrics-strip admin-kpis" aria-label="关键运行指标">
      <div class={attentionTotal ? 'needs-attention' : ''}>
        <dt>需要处理</dt>
        <dd>{overview ? number(attentionTotal, 0) : '—'}</dd>
        <small>转存与片源</small>
      </div>
      <div>
        <dt>正在追更</dt>
        <dd>{staging ? number(watchingCount, 0) : '—'}</dd>
        <small>部作品 / 季</small>
      </div>
      <div>
        <dt>待上架</dt>
        <dd>{staging ? number(stagingPending, 0) : '—'}</dd>
        <small>条记录</small>
      </div>
    </dl>

    <div class="split admin-dash-split">
      <div class="stack admin-dash-main">
        <section class="dash-section stack" aria-label="需要你处理">
          <div class="section-head">
            <h2>需要你处理</h2>
            <button type="button" class="button-ghost" onClick={() => void navigate('#transfers')}>转存列表</button>
          </div>
          <div class="record-list">
            {attentionRows.map(row => <div key={row.key} class="record-row">
              <div class="record-main">
                <strong>{row.title}</strong>
                <div class="record-meta">
                  <span class={'chip ' + row.tone}>{row.badge}</span>
                  <span class="quiet">{row.meta}</span>
                </div>
              </div>
              <div class="record-actions">
                <button type="button" class={row.primary ? 'button button-primary' : 'button-secondary'}
                  onClick={() => void navigate(row.target)}>{row.cta}</button>
              </div>
            </div>)}
            {!attentionRows.length && <div class="record-row is-empty">
              <div class="record-main">
                <strong>当前无需人工干预</strong>
                <div class="record-meta"><span class="quiet">转存、锁源巡检和通道状态目前都运行正常。</span></div>
              </div>
              <div class="record-actions">
                <button type="button" class="button-secondary" onClick={() => void navigate('#overview')}>运行与空间</button>
              </div>
            </div>}
          </div>
        </section>

        <section class="dash-section stack" aria-label="最近任务">
          <div class="section-head">
            <h2>最近任务</h2>
            <button type="button" class="button-ghost" onClick={() => void navigate('#automation')}>全部记录</button>
          </div>
          <div class="record-list">
            {runs.slice(0, 4).map((run, idx) => {
              const id = run.run_id || run.id || '';
              const title = run.operation_title || operationNames[run.operation_id || ''] || operationNames[run.task || ''] || run.task || '维护任务';
              return <div key={id || idx} class="record-row">
                <div class="record-main">
                  <strong>{title}</strong>
                  <div class="record-meta">
                    <span class={'chip ' + (run.status || 'unknown')}>{state(run.status)}</span>
                    <span class="quiet">{run.scope_summary || run.scope_label || '全库范围'}</span>
                    <span class="quiet">{date(run.finished_at || run.started_at)}</span>
                  </div>
                </div>
                <div class="record-actions">
                  <button type="button" class="button-secondary"
                    onClick={() => void navigate(id ? `#tasks/${encodeURIComponent(id)}` : '#automation')}>查看详情</button>
                </div>
              </div>;
            })}
            {!runs.length && <div class="record-row is-empty">
              <div class="record-main">
                <strong>暂无近期维护任务</strong>
                <div class="record-meta"><span class="quiet">运行计划或单次维护后，这里会列出最近执行记录。</span></div>
              </div>
              <div class="record-actions">
                <button type="button" class="button-secondary" onClick={() => void navigate('#automation')}>打开任务中心</button>
              </div>
            </div>}
          </div>
        </section>
      </div>

      <aside class="stack admin-dash-side">
        <section class="inset dash-channel-card stack" aria-label="夸克通道状态">
          <div class="section-head">
            <strong>夸克通道</strong>
          </div>
          <div class="channel-status-line">
            <span>{cookieOk && openlistOk ? '连接与写入就绪' : cap.cookie_status || '服务能力待核验'}</span>
            <span class={'chip ' + (cookieOk ? 'done' : 'warning')}>{cookieOk ? '已检测' : '待验证'}</span>
          </div>
          <p class="quiet">
            OpenList {openlistOk ? '可写' : cap.openlist_reason || '未就绪'} · 搜索源 {number(nodes, 0)} 个已启用。
          </p>
          <button type="button" class="button-secondary channel-manage-btn" onClick={() => void navigate('#configuration')}>
            管理接入
          </button>
        </section>

        <section class="dash-section stack" aria-label="快速开始">
          <div class="section-head">
            <strong>快速开始</strong>
          </div>
          <div class="record-list quick-start-list">
            <div class="record-row">
              <div class="record-main">
                <strong>检查一部作品</strong>
                <div class="record-meta"><span class="quiet">核对元数据、保护与字幕</span></div>
              </div>
              <div class="record-actions">
                <button type="button" class="button-secondary" onClick={() => void navigate('#enhance')}>选择作品</button>
              </div>
            </div>
            <div class="record-row">
              <div class="record-main">
                <strong>调整保留策略</strong>
                <div class="record-meta"><span class="quiet">查看配额、保护和到期</span></div>
              </div>
              <div class="record-actions">
                <button type="button" class="button-secondary" onClick={() => void navigate('#lifecycle')}>打开</button>
              </div>
            </div>
            <div class="record-row">
              <div class="record-main">
                <strong>管理搜索节点</strong>
                <div class="record-meta"><span class="quiet">测速与节点开关</span></div>
              </div>
              <div class="record-actions">
                <button type="button" class="button-secondary" onClick={() => void navigate('#sources')}>打开</button>
              </div>
            </div>
          </div>
        </section>
      </aside>
    </div>
  </div>;
}
