import { useEffect, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { ResponsiveTable } from '../../components/ResponsiveTable';
import { LocalNotice, PageHeading, date, errorMessage, isAbort, number, state, type NoticeState } from '../settings/pageSupport';
interface StagingItem {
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
  title: string;
  next_air_date?: string;
  typical_air_hour?: number | null;
  is_user_watching?: boolean
}
interface StagingResponse {
  items: StagingItem[];
  calendar: CalendarItem[]
}
export default function StagingPage() {
  const { request } = usePageScope();
  const [data, setData] = useState<StagingResponse>({
      items: [],
      calendar: []
    });
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<NoticeState>({
      text: ''
    });
  async function load() {
    setBusy(true);
    try {
      setData(await request<StagingResponse>('/api/admin/staging',
          {
            sequenceKey: 'staging'
          }));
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
    >刷新孵化池</button>
  }
  >暂未出源的作品等待复核；已订阅剧集按追更日历检查。</PageHeading>
  <LocalNotice id="stagingMessage" value={
    notice
  }
  />
  <dl class="metrics-strip metrics-grid" aria-label="孵化与追更摘要">
    <div><dt>等待复核</dt><dd>{data.items.length}</dd></div>
    <div><dt>追更作品</dt><dd>{data.calendar.length}</dd></div>
    <div><dt>正在追看</dt><dd>{data.calendar.filter(item => item.is_user_watching).length}</dd></div>
    <div><dt>已排播出日</dt><dd>{data.calendar.filter(item => item.next_air_date).length}</dd></div>
  </dl>
  <div class="staging-grid">
  <section class="section">
  <div class="section-head"><div><h2>孵化池</h2><p>等待新源，按下次检查时间复核。</p></div><span class="chip pending">{data.items.length} 项</span></div>
  <ResponsiveTable<StagingItem> id="stagingRows" rows={
    data.items
  }
  loading={
    busy
  }
  rowKey={
    row => String(row.id ?? `${row.title}`)
  }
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
    ]
  }
  />
  </section>
  <section class="section">
  <div class="section-head"><div><h2>追更日历</h2><p>已订阅作品的播出安排。</p></div><span class="chip watching">{data.calendar.length} 部</span></div>
  <ResponsiveTable<CalendarItem> id="calendarRows" rows={
    data.calendar
  }
  rowKey={
    row => String(row.id ?? `${row.title}`)
  }
  empty="目前没有追更计划，订阅在更作品后查看。" columns={
    [
      {
        key: 'title',
        label: '作品',
        render: row => <strong>{
          row.title
        }
        </strong>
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
    ]
  }
  />
  </section>
  </div>
  </div>;
}
