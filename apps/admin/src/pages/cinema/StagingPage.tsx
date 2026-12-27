import { useEffect, useRef, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { ResponsiveTable } from '../../components/ResponsiveTable';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { LocalNotice, PageHeading, date, errorMessage, isAbort, number, state, type NoticeState } from '../settings/pageSupport';
import { taskErrorNames } from '../../core/model';

interface StagingItem {
  tmdb_id?: number;
  media_type?: string;
  id?: number;
  title: string;
  cat?: string;
  year?: number;
  status: string;
  retry_count?: number;
  next_check_at?: number | string
}
interface CalendarItem {
  id?: number;
  tmdb_id?: number;
  title: string;
  cat?: string;
  season?: number;
  next_air_date?: string;
  typical_air_hour?: number | null;
  is_user_watching?: boolean;
  lane?: string;
  retry_at?: number;
  attempted?: number;
  last_issue?: string | null
}
interface ScheduleSummary {
  watching: number;
  delivery: number;
  series: number;
  discovery: number;
  retired: number;
  eligible: number;
  waiting: number;
  pending: number
}
interface StagingResponse {
  items: StagingItem[];
  calendar: CalendarItem[];
  schedule?: ScheduleSummary
}
function queueLabel(row: CalendarItem) {
  if (row.lane === 'delivery') return '待刷新或预热';
  if (row.lane === 'discovery') return '由孵化池检查';
  if (row.retry_at && row.retry_at * 1000 > Date.now()) return '失败退避';
  if (row.lane === 'watching') return '在看优先';
  return row.lane ? '按日历检查' : '待确认';
}

export default function StagingPage() {
  const { request } = usePageScope();
  const [view, setView] = useState<'pool' | 'calendar'>('pool');
  const tabs = useRef<HTMLDivElement>(null);
  const panels = useRef<HTMLDivElement>(null);
  const [data, setData] = useState<StagingResponse>({ items: [], calendar: [] });
  const [loaded, setLoaded] = useState(false);
  const summary = data.schedule;
  const calendarCount = summary
    ? summary.watching + summary.delivery + summary.series + summary.discovery
    : data.calendar.length;
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<NoticeState>({
      text: ''
    });
  function selectView(next: 'pool' | 'calendar') {
    if (next === view) return;
    const pastStart = panels.current && tabs.current
      && panels.current.getBoundingClientRect().top < tabs.current.getBoundingClientRect().bottom;
    setView(next);
    if (pastStart) requestAnimationFrame(() => panels.current?.scrollIntoView({ block: 'start', behavior: 'instant' }));
  }
  async function load() {
    setBusy(true);
    try {
      setData(await request<StagingResponse>('/api/admin/staging',
          {
            sequenceKey: 'staging'
          }));
      setLoaded(true);
      setNotice({
          text: '孵化池与追更日历已更新。',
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
  useEffect(() => {
      void load();
    },
    []);
  return <div class="stack staging-page">
  <PageHeading title="孵化与追更" actions={
    <button id="refreshStaging" disabled={
      busy
    }
    onClick={
      () => void load()
    }
    >刷新列表</button>
  }
  >暂未出源的作品等待复核；已订阅剧集按追更日历检查。</PageHeading>
  <LocalNotice id="stagingMessage" value={
    notice
  }
  />
  <dl class="metrics-strip metrics-grid" aria-label="孵化与追更摘要">
    <div><dt>本轮可检查</dt><dd>{number(summary?.eligible, 0)}</dd></div>
    <div><dt>失败退避</dt><dd>{number(summary?.waiting, 0)}</dd></div>
    <div><dt>由孵化池检查的季</dt><dd>{number(summary?.discovery, 0)}</dd></div>
    <div><dt>待上架作品</dt><dd>{number(summary?.pending, 0)}</dd></div>
  </dl>
  {!loaded && <p class="muted">{busy ? '正在读取追更安排…' : '尚未取得追更安排。'}</p>}
  {loaded && <>
  <div ref={tabs} class="staging-tabs" role="tablist" aria-label="待上架与追更列表"
    onKeyDown={event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === 'Home' ? 'pool' : event.key === 'End' ? 'calendar' : view === 'pool' ? 'calendar' : 'pool';
      selectView(next);
      tabs.current?.querySelector<HTMLButtonElement>(next === 'pool' ? '#stagingPoolTab' : '#stagingCalendarTab')?.focus();
    }}>
    <button id="stagingPoolTab" type="button" role="tab" aria-selected={view === 'pool'}
      aria-controls="stagingPoolPanel" tabIndex={view === 'pool' ? 0 : -1} onClick={() => selectView('pool')}>
      待上架<span class="staging-tab-count">{summary?.pending ?? data.items.length}</span>
    </button>
    <button id="stagingCalendarTab" type="button" role="tab" aria-selected={view === 'calendar'}
      aria-controls="stagingCalendarPanel" tabIndex={view === 'calendar' ? 0 : -1} onClick={() => selectView('calendar')}>
      追更日历<span class="staging-tab-count">{calendarCount}</span>
    </button>
  </div>
  <div ref={panels} class="staging-grid">
  <section id="stagingPoolPanel" class="section" role="tabpanel" aria-labelledby="stagingPoolTab" hidden={view !== 'pool'}>
  <div class="section-head"><div><h2>孵化池</h2><p>等待新源，按下次检查时间复核。
    {summary && summary.pending > data.items.length && `仅列出前 ${data.items.length} 项。`}</p></div><span class="chip pending">{data.items.length} 项</span></div>
  <ResponsiveTable<StagingItem> id="stagingRows" rows={
    data.items
  }
  loading={
    busy
  }
  rowKey={row => String(row.id ?? `${row.media_type}:${row.tmdb_id ?? row.title}`)}
  empty="孵化池为空。暂未出源的新片将进入这里等待复核。" columns={
    [
      {
        key: 'title',
        label: '作品',
        render: row => <>
        <strong>{
          row.title
        }
        </strong>
        <small class="muted">{
          row.cat || '分类待确认'
        }
        · {
          row.year || '年份待确认'
        }
        </small>
        </>
      },
      {
        key: 'status',
        label: '状态',
        render: row => <span class={'chip ' + row.status}>{state(row.status)}</span>
      },
      {
        key: 'retry',
        label: '重试次数',
        render: row => number(row.retry_count || 0,
          0)
      },
      {
        key: 'next',
        label: '下次检查',
        render: row => date(row.next_check_at)
      },
      {
        key: 'actions', label: '操作',
        render: row => <DialogDisclosure id={`stagingDetail-${data.items.indexOf(row)}`}
          title={row.title} label="检查详情">
          <dl class="structured-report">
            <div><dt>作品</dt><dd>{row.title}</dd></div>
            <div><dt>分类与年份</dt><dd>{row.cat || '待确认'} · {row.year || '待确认'}</dd></div>
            <div><dt>当前状态</dt><dd>{state(row.status)}</dd></div>
            <div><dt>重试次数</dt><dd>{number(row.retry_count || 0, 0)}</dd></div>
            <div><dt>下次检查</dt><dd>{date(row.next_check_at)}</dd></div>
          </dl>
          <p class="muted">作品按计划等待新源。查看详情不会触发重新搜索或转存。</p>
        </DialogDisclosure>,
      },
    ]
  }
  />
  </section>
  <section id="stagingCalendarPanel" class="section" role="tabpanel" aria-labelledby="stagingCalendarTab" hidden={view !== 'calendar'}>
  <div class="section-head"><div><h2>追更日历</h2><p>在看作品优先。已写入的分集先完成刷新或预热，其余按播出日核查。
    {calendarCount > data.calendar.length && `仅列出前 ${data.calendar.length} 季。`}</p></div><span class="chip watching">{calendarCount} 季</span></div>
  <ResponsiveTable<CalendarItem> id="calendarRows" rows={
    data.calendar
  }
  rowKey={
    row => String(row.id ?? `${row.tmdb_id}:${row.season}:${row.title}`)
  }
  empty="目前没有追更计划，订阅在更作品后查看。" columns={
    [
      {
        key: 'title',
        label: '作品',
        render: row => <strong>{row.title}{row.season ? ` · 第 ${row.season} 季` : ''}</strong>
      },
      {
        key: 'date',
        label: '下一播出日',
        render: row => row.next_air_date || '待确认'
      },
      {
        key: 'hour',
        label: '常见时段',
        render: row => row.typical_air_hour == null ? '待确认' : `${String(row.typical_air_hour).padStart(2, '0')}:00`
      },
      {
        key: 'watch',
        label: '观看状态',
        render: row => <span class={'chip ' + (row.is_user_watching ? 'watching' : 'disabled')}>{row.is_user_watching ? '正在追看' : '常规追更'}</span>
      },
      {
        key: 'queue', label: '调度状态',
        render: row => <span class="chip pending">{queueLabel(row)}</span>
      },
      {
        key: 'actions', label: '操作',
        render: row => <DialogDisclosure id={`calendarDetail-${data.calendar.indexOf(row)}`}
          title={`${row.title} · 追更安排`} label="查看安排">
          <dl class="structured-report">
            <div><dt>作品</dt><dd>{row.title}</dd></div>
            <div><dt>下一播出日</dt><dd>{row.next_air_date || '待确认'}</dd></div>
            <div><dt>常见时段</dt><dd>{row.typical_air_hour == null ? '待确认' : `${String(row.typical_air_hour).padStart(2, '0')}:00`}</dd></div>
            <div><dt>观看状态</dt><dd>{row.is_user_watching ? '正在追看' : '常规追更'}</dd></div>
            <div><dt>调度队列</dt><dd>{queueLabel(row)}</dd></div>
            <div><dt>上次检查</dt><dd>{row.attempted ? date(row.attempted) : '暂无记录'}</dd></div>
            <div><dt>下次可检查</dt><dd>{row.lane === 'delivery' ? '下一轮重试交付'
              : row.lane === 'discovery' ? '以孵化池安排为准'
              : row.retry_at && row.retry_at * 1000 > Date.now()
                ? `${date(row.retry_at)} 后按播出日核查` : '按播出日轮候'}</dd></div>
            {row.last_issue && <div><dt>上次未完成</dt>
              <dd>{taskErrorNames[row.last_issue] || '检查未完成'}</dd></div>}
          </dl>
          <p class="muted">播出安排来自已订阅作品。实际有源情况以每次检查结果为准。</p>
        </DialogDisclosure>,
      },
    ]
  }
  />
  </section>
  </div>
  </>}
  </div>;
}
