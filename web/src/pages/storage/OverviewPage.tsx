import { useEffect, useRef, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { navigate } from '../../state/router';
import { adminAttentionCount } from '../../state/workspace';
import { notify } from '../../state/feedback';
import { ObiStrip } from '../../components/ObiStrip';
import { CalibratedGauge } from '../../components/CalibratedGauge';
import { ResponsiveTable } from '../../components/ResponsiveTable';
import { BusinessDialog } from '../../components/BusinessDialog';
import { Icon } from '../../components/Icons';
import { LocalNotice, PageHeading, date, errorMessage, isAbort, number, state, type NoticeState } from '../settings/pageSupport';
interface Capability {
  cookie_alive?: boolean;
  cookie_status?: string;
  openlist_writable?: boolean;
  openlist_write?: boolean;
  openlist_reason?: string;
  plugins?: {
    enabled_count?: number
  };
  search_enabled_nodes?: number;
  enabled_nodes?: number;
  search_nodes?: number;
  probe_time?: number | string;
  checked_at?: number | string;
  probed_at?: number | string;
  last_probe_at?: number | string;
}
interface Activity {
  id: number;
  title: string;
  cat?: string;
  season?: number;
  episode?: number;
  status?: string;
  updated_at?: number | string;
  played_at?: number | string;
  size_gb?: number;
  play_count?: number
}
interface Overview {
  capability?: Capability;
  stats?: {
    done?: number;
    playback_access_sessions?: number;
    plays?: number;
    failed?: number
  };
  audit_summary?: Record<string,
  number>;
  strm_summary?: {
    registered?: number;
    active_done?: number
  };
  recent_transfers?: Activity[];
  recent_plays?: Activity[];
  playback_metric?: string;
  server_time?: number
}
const quietAuditStates = new Set(['ok', 'matched', 'done', 'verified', 'preserved', 'healthy', 'complete', 'completed']);
interface Folder {
  name: string;
  size_gb: number;
  modified?: number | string
}
interface Quota {
  quota_scope: string;
  account_total_gb: number;
  account_used_gb: number;
  total_gb: number;
  quota_limit_gb: number;
  quota_target_gb: number;
  folder_count: number;
  top_folders: Folder[]
}
function ActivityList({
    items,
    play
  }
  : {
    items: Activity[];
    play: boolean
  }) {
  return <ul class="activity-list">{
    items.slice(0,
      8).map(item => <li key={
        item.id
      }
      >
      <strong>{
        item.title || '未命名作品'
      }
      </strong>
      <span class="muted">{
        [item.season ? `第 ${item.season} 季` : '',
          item.episode ? `第 ${item.episode} 集` : '',
          play ? '播放访问' : state(item.status),
          date(play ? item.played_at : item.updated_at)].filter(Boolean).join(' · ')
      }
      </span>
      </li>)
  }
  {
    !items.length && <li class="muted">{
      play ? '尚无播放访问记录。' : '尚无转存记录。'
    }
    </li>
  }
  </ul>;
}
export default function OverviewPage() {
  const { request } = usePageScope();
  const [data, setData] = useState<Overview>({
    });
  const [quota, setQuota] = useState<Quota | null>(null);
  const [busy, setBusy] = useState(false);
  const [quotaBusy, setQuotaBusy] = useState(false);
  const [quotaOpen, setQuotaOpen] = useState(false);
  const quotaOrigin = useRef<HTMLElement | null>(null);
  const [notice, setNotice] = useState<NoticeState>({
      text: ''
    });
  const [quotaNotice, setQuotaNotice] = useState<NoticeState>({
      text: ''
    });
  async function load() {
    setBusy(true);
    try {
      setData(await request<Overview>('/api/admin/overview',
          {
            sequenceKey: 'overview'
          }));
      setNotice({
          text: '运行概览已更新。',
          tone: 'success'
        });
    }
    catch (error) {
      if (!isAbort(error)) setNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      setBusy(false);
    }
  }
  async function loadQuota(origin?: HTMLElement) {
    if (quotaBusy) return;
    if (origin) quotaOrigin.current = origin;
    setQuotaOpen(true);
    setQuotaBusy(true);
    setQuotaNotice({ text: '正在读取网盘空间…' });
    try {
      setQuota(await request<Quota>('/api/admin/quota',
          {
            sequenceKey: 'quota'
          }));
      setQuotaNotice({
          text: '空间统计已更新，未执行清理。',
          tone: 'success'
        });
      notify('空间统计已更新，未执行清理。',
        'success');
    }
    catch (error) {
      if (!isAbort(error)) setQuotaNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      setQuotaBusy(false);
    }
  }
  useEffect(() => {
      void load();
    },
    []);
  const cap = data.capability || {
  };
  const nodes = cap.plugins?.enabled_count ?? cap.search_enabled_nodes ?? cap.enabled_nodes ?? cap.search_nodes ?? 0;
  const probe = cap.probe_time || cap.checked_at || cap.probed_at || cap.last_probe_at;
  const account = quota?.quota_scope === 'account' && quota.account_total_gb > 0;
  const used = quota ? account ? quota.account_used_gb : quota.total_gb : 0;
  const total = quota ? account ? quota.account_total_gb : quota.quota_limit_gb : 0;
  const percent = total > 0 ? Math.min(100,
    Math.max(0,
      used / total * 100)) : 0;
  const auditAttention = Object.entries(data.audit_summary || {})
    .filter(([key]) => !quietAuditStates.has(key.toLowerCase()))
    .reduce((total, [, value]) => total + Number(value || 0), 0);
  const transferAttention = (data.recent_transfers || []).filter(item =>
    ['pending', 'searching', 'found', 'saving', 'failed', 'error'].includes(String(item.status || '').toLowerCase())).length;
  const capabilityAttention = Number(cap.cookie_alive === false) + Number(cap.openlist_writable === false && cap.openlist_write !== true);
  const attentionCount = auditAttention + transferAttention + capabilityAttention;
  useEffect(() => {
    adminAttentionCount.value = attentionCount;
  }, [attentionCount]);
  const attentionItems = [
    auditAttention ? `锁源巡检 ${auditAttention} 项需复核` : '',
    transferAttention ? `转存队列 ${transferAttention} 项待处理` : '',
    capabilityAttention ? '账号或存储能力待核验' : '',
  ].filter(Boolean);
  return <div class="stack overview-page">
  <PageHeading title="运行与空间" actions={
    <button id="refreshOverview" disabled={
      busy
    }
    onClick={
      () => void load()
    }
    >刷新概览</button>
  }
  >
  <span id="capability">{
    cap.cookie_status || '账号尚未验证'
  }
  · {
    cap.openlist_reason || '存储能力尚未验证'
  }
  </span>
  </PageHeading>
  <LocalNotice id="overviewMessage" value={
    notice
  }
  />
  <section id="overviewAttention" class={'overview-attention ' + (attentionCount ? 'has-attention' : 'is-clear')} aria-label="需要你处理">
    <div class="overview-attention-mark" aria-hidden="true"><Icon name={attentionCount ? 'warning' : 'check'} /></div>
    <div><span class="overview-attention-kicker">需要你处理</span>
      <h2>{attentionCount ? `${attentionCount} 项状态需要留意` : '当前无需人工干预'}</h2>
      <p>{attentionItems.length ? attentionItems.join(' · ') : '点播、巡检和存储能力都在安静运行。'}</p>
    </div>
    {attentionCount > 0 && <button type="button" class="button-secondary" onClick={() => void navigate('#transfers')}>查看处理入口</button>}
  </section>
  <dl id="metrics" class="metrics-strip metrics-grid">{
    [['已保存',
        data.stats?.done || 0],
      ['播放访问会话',
        data.stats?.playback_access_sessions ?? data.stats?.plays ?? 0],
      ['失败记录',
        data.stats?.failed || 0],
      ['STRM 登记',
        data.strm_summary?.registered || 0]].map(([label,
          value]) => <div key={
        String(label)
      }
      >
      <dt>{
        label
      }
      </dt>
      <dd>{
        number(Number(value),
          0)
      }
      </dd>
      </div>)
  }
  </dl>
  <section id="overviewCapabilities" class="service-status-band" aria-label="服务能力状态">
  <ObiStrip items={
    [
      {
        label: '账号凭据',
        value: cap.cookie_alive === true || cap.cookie_status === 'alive' ? '已验证' : cap.cookie_status || '待核实',
        tone: cap.cookie_alive ? 'good' : 'warning'
      },
      {
        label: 'OpenList 写入',
        value: cap.openlist_writable === true || cap.openlist_write === true ? '可写' : cap.openlist_reason || '待探测'
      },
      {
        label: '活跃搜索源',
        value: `${number(nodes, 0)} 个已启用`
      },
      {
        label: '最近探针',
        value: date(probe)
      },
    ]
  }
  />
  <button onClick={
    () => void navigate('#tools')
  }
  >前往账号与诊断</button>
  </section>
  <p class="muted">播放访问是入口会话计数，不代表完整观看。当前活跃保存 {
    number(data.strm_summary?.active_done || 0,
      0)
  }
  项 · 服务端时间 {
    date(data.server_time)
  }
  </p>
  <div class="overview-grid">
  <section class="section overview-storage">
  <div class="page-heading">
  <div>
  <h2>存储水位</h2>
  <p class="muted">按需统计点播目录，仅读取空间数据。</p>
  </div>
  <button id="quota" disabled={
    quotaBusy
  }
  onClick={
    event => void loadQuota(event.currentTarget)
  }
  >{
    quotaBusy ? '正在统计…' : '统计网盘空间'
  }
  </button>
  </div>
  {quotaNotice.text && <button id="quotaLastResult" type="button" class="button-secondary"
    onClick={event => { quotaOrigin.current = event.currentTarget; setQuotaOpen(true); }}>
    {quotaBusy ? '查看统计进度' : '查看最近空间统计'}
  </button>}
  {quota && <p class="muted">上次统计：{number(used)} / {number(total)} GiB · 使用率 {number(percent)}%</p>}
  <p class="muted">点击统计，在详情中查看当前占用、清理阈值与目录分布。</p>
  {quotaOpen && <BusinessDialog id="quotaDialog" titleId="quotaDialogTitle" title="网盘空间统计"
    closeId="quotaDialogClose" returnFocus={quotaOrigin.current}
    fallbackFocus={() => document.getElementById('quotaLastResult')} onClose={() => setQuotaOpen(false)}>
  <LocalNotice id="quotaMessage" value={
    quotaNotice
  }
  />
  {
    !quota && <p id="quotaEmpty" class="empty-state">点击“统计网盘空间”获取当前占用；不会执行清理。</p>
  }
  {
    quota && <div id="quotaData" class="stack">
    <div class="toolbar">
    <strong id="accountUsage">{
      number(used)
    }
    / {
      number(total)
    }
    GiB</strong>
    <span id="quotaPercent" class="muted">{
      account ? '整盘使用率 ' : '清理阈值参考 '
    }
    {
      number(percent)
    }
    %</span>
    </div>
    <div id="quotaProgress" role="meter" aria-label="存储使用率" aria-valuenow={
      Math.round(percent)
    }
    aria-valuemin={
      0
    }
    aria-valuemax={
      100
    }
    >
    <div id="quotaFill">
    <CalibratedGauge value={
      percent
    }
    max={
      100
    }
    marks={
      [{
          value: 70,
          label: '70% 回落参考'
        },
        {
          value: 85,
          label: '85% 触发参考'
        }
      ]
    }
    label="存储使用率" />
    </div>
    </div>
    <p id="vodUsage">点播专区 {
      number(quota.total_gb)
    }
    GiB · {
      number(quota.folder_count,
        0)
    }
    个目录</p>
    <p id="quotaLimits" class="muted">清理触发 {
      number(quota.quota_limit_gb)
    }
    GiB / 回落目标 {
      number(quota.quota_target_gb)
    }
    GiB{
      !account ? ' · 当前未取得整盘配额，标尺仅作比例参考；实际阈值以 GiB 为准。' : ''
    }
    </p>
    <ResponsiveTable<Folder> id="topFolders" rows={
      quota.top_folders || []
    }
    rowKey={
      row => row.name
    }
    empty="暂无点播目录。" columns={
      [
        {
          key: 'name',
          label: '目录',
          render: row => <strong>{
            row.name
          }
          </strong>
        },
        {
          key: 'size',
          label: '占用',
          render: row => `${number(row.size_gb)} GiB`
        },
        {
          key: 'modified',
          label: '最近变动',
          render: row => date(row.modified)
        },
      ]
    }
    />
    </div>
  }
  <div class="dialog-return">
    <button type="button" class="button-secondary" disabled={quotaBusy} onClick={() => void loadQuota()}>重新统计空间</button>
    <button type="button" class="button-secondary" onClick={() => setQuotaOpen(false)}>返回页面</button>
  </div>
  </BusinessDialog>}
  </section>
  <section class="section overview-audit">
  <h2>锁源巡检</h2>
  <dl id="overviewAudit" class="audit-summary-list">{
    Object.entries(data.audit_summary || {
      }).map(([key,
          count]) => <div key={
        key
      }
      >
      <dt>{
        state(key)
      }
      </dt>
      <dd>{
        number(count,
          0)
      }
      </dd>
      </div>)
  }
  {
    !Object.keys(data.audit_summary || {
      }).length && <p class="muted">尚无锁源巡检记录。</p>
  }
  </dl>
  </section>
  </div>
  <div id="overviewActivity" class="split">
  <section class="section">
  <div class="section-head"><h2>最近转存</h2><button type="button" class="button-ghost" onClick={() => void navigate('#transfers')}>查看全部</button></div>
  <ActivityList items={
    data.recent_transfers || []
  }
  play={
    false
  }
  />
  </section>
  <section class="section">
  <div class="section-head"><h2>最近播放访问</h2><span class="muted">入口会话</span></div>
  <ActivityList items={
    data.recent_plays || []
  }
  play />
  </section>
  </div>

  </div>;
}
