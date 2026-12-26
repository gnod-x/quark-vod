import type { ComponentChildren } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { Icon } from '../../components/Icons';
import { usePageScope } from '../../core/hooks';
import { cinemaVisit, updateCinemaFilters } from '../../state/cinemaHistory';
import { navigate } from '../../state/router';
import { isAbort } from '../settings/pageSupport';
import type { CinemaItem } from './types';

interface CalendarRow {
  tmdb_id?: number;
  title: string;
  cat?: string;
  season?: number;
  next_air_date?: string;
  typical_air_hour?: number | null;
  is_user_watching?: boolean;
  lane?: string;
}

interface FollowingProps {
  items: CinemaItem[];
  loading: boolean;
  onRefresh: () => void;
  openWork: (item: CinemaItem, focus: string) => void;
  poster: (item: CinemaItem) => ComponentChildren;
}

const seasonName = (season?: number) =>
  season === 0 ? '特别篇' : season ? `第 ${season} 季` : '';

function airDate(value?: string) {
  if (!value || value === '9999-12-31' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return '';
  const day = new Date(value);
  return Number.isFinite(day.getTime()) && day.toISOString().startsWith(value) ? value : '';
}

const ended = (row: CalendarRow) => row.lane === 'retired' || row.next_air_date === '9999-12-31';

function calendarDays(rows: CalendarRow[], today: string, showAll: boolean) {
  const groups = new Map<string, CalendarRow[]>();
  const cutoff = new Date(Date.parse(today) - 7 * 86400000).toISOString().slice(0, 10);
  for (const row of rows) {
    const day = ended(row) ? 'retired' : airDate(row.next_air_date);
    if (!showAll && (day === 'retired' || (day && day < cutoff && !row.is_user_watching))) continue;
    if (!groups.has(day)) groups.set(day, []);
    groups.get(day)!.push(row);
  }
  // Preserve the server's priority within a day. Show the nearest dates first.
  return [...groups].sort(([left], [right]) => {
    if (left === right) return 0;
    if (left === 'retired' || right === 'retired') return left === 'retired' ? 1 : -1;
    if (!left || !right) return left ? -1 : 1;
    if ((left < today) !== (right < today)) return left < today ? 1 : -1;
    return left < today ? right.localeCompare(left) : left.localeCompare(right);
  });
}

function CalendarEntry({ row, openWork }: { row: CalendarRow; openWork: FollowingProps['openWork'] }) {
  const ident = row.tmdb_id;
  const season = seasonName(row.season);
  const info = <>
    <span class="following-info">
      <strong>{row.title}</strong>
      <span class="following-meta">
        {season && <span>{season}</span>}
        {!ended(row) && <span class={row.is_user_watching ? 'following-priority' : undefined}>
          {row.is_user_watching ? '在看优先' : row.lane === 'discovery' ? '待上架' : '按日历检查'}
        </span>}
      </span>
    </span>
    {!ended(row) && row.typical_air_hour != null &&
      <span class="following-hour">常见 {String(row.typical_air_hour).padStart(2, '0')}:00</span>}
  </>;
  if (!ident || ident <= 0 || !Number.isSafeInteger(ident)) return <div class="following-entry">{info}</div>;
  const id = `calendar-work-${ident}-${row.season ?? ''}`;
  return <button type="button" class="following-entry" id={id} onClick={() => openWork({
    id: ident, media_type: 'tv', title: row.title, cat: row.cat || '',
    season: row.season, variety: row.cat === '综艺', poster: '',
  }, '#' + id)}>
    <span class="screen-reader-only">查看季集</span>
    {info}
    <Icon name="chevron" />
  </button>;
}

function Calendar({ days, today, openWork }: {
  days: ReturnType<typeof calendarDays>; today: string; openWork: FollowingProps['openWork'];
}) {
  if (!days.length) return <p class="empty-state">目前没有追更日程安排。</p>;

  return <div class="following-schedule">
    {days.map(([date, entries]) => <section key={date} class="following-day">
      <h2>
        {date === 'retired' ? '已完结' : date ? <time dateTime={date}>{date}</time> : '日期待确认'}
        {date && date !== 'retired' && <span>{date === today ? '今天' :
          new Date(date + 'T12:00:00').toLocaleDateString('zh-CN', { weekday: 'short' })}</span>}
      </h2>
      <ul>
        {entries.map(row => <li key={JSON.stringify([row.tmdb_id, row.title, row.season])}>
          <CalendarEntry row={row} openWork={openWork} />
        </li>)}
      </ul>
    </section>)}
  </div>;
}

export function Following({ items, loading, onRefresh, openWork, poster }: FollowingProps) {
  const { request } = usePageScope();
  const tabs = useRef<HTMLDivElement>(null);
  const header = useRef<HTMLDivElement>(null);
  const restoreCalendar = useRef(cinemaVisit.peek().focus?.startsWith('#calendar-work-'));
  const { followingView: view, calendarAll } = cinemaVisit.value.filters.value;
  const series = view === 'series';
  const [rows, setRows] = useState<CalendarRow[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  async function loadCalendar() {
    if (busy) return;
    setBusy(true);
    setFailed(false);
    try {
      const result = await request<{ calendar: CalendarRow[] }>('/api/admin/staging?include_retired=1', {
        sequenceKey: 'cinema-calendar',
      });
      if (!Array.isArray(result.calendar)) throw new Error('Missing calendar');
      setRows(result.calendar);
    } catch (error) {
      if (!isAbort(error)) setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    if (!series && !rows && !busy && !failed) void loadCalendar();
  }, [series, rows, busy, failed]);

  useEffect(() => {
    if (!restoreCalendar.current || !rows || series) return;
    restoreCalendar.current = false;
    const { focus, scrollY } = cinemaVisit.peek();
    if (focus) document.querySelector<HTMLElement>(focus)?.focus({ preventScroll: true });
    if (scrollY !== undefined) window.scrollTo({ top: scrollY, behavior: 'instant' });
  }, [series, rows]);

  function select(next: typeof view) {
    if (next === view) return;
    const bar = tabs.current;
    if (bar && header.current && header.current.getBoundingClientRect().bottom < bar.getBoundingClientRect().top) {
      header.current.scrollIntoView({ block: 'start', behavior: 'instant' });
    }
    updateCinemaFilters({ followingView: next });
  }

  const refreshing = loading || (!series && busy);
  const now = new Date();
  const today = [now.getFullYear(), String(now.getMonth() + 1).padStart(2, '0'),
    String(now.getDate()).padStart(2, '0')].join('-');
  const days = useMemo(() => calendarDays(rows ?? [], today, calendarAll), [rows, today, calendarAll]);
  const visibleCount = days.reduce((count, [, entries]) => count + entries.length, 0);
  return <section class="cinema-following-section">
    <div ref={header} class="cinema-browse-header cinema-page-head">
      <h1>我的追更</h1>
      <div class="following-tools">
        <button type="button" class="button-secondary" onClick={() => void navigate('#staging')}>待上架与日历</button>
        <button id="cinemaRefresh" type="button" class="button-ghost" disabled={refreshing}
          onClick={() => {
            onRefresh();
            if (!series) void loadCalendar();
          }} aria-label={series ? '刷新在看作品' : '刷新追更日历'}>
          <Icon name="refresh" class={refreshing ? 'is-spinning' : undefined} />
        </button>
      </div>
    </div>

    <div ref={tabs} class="subtabs cinema-following-tabs" role="tablist" aria-label="追更视图"
      onKeyDown={event => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        const next = event.key === 'Home' ? 'series' : event.key === 'End' ? 'calendar'
          : series ? 'calendar' : 'series';
        select(next);
        tabs.current?.querySelector<HTMLButtonElement>('#following-' + next)?.focus({ preventScroll: true });
      }}>
      <button type="button" id="following-series" role="tab" aria-controls="followingSeries"
        aria-selected={series} tabIndex={series ? 0 : -1} onClick={() => select('series')}>在看作品</button>
      <button type="button" id="following-calendar" role="tab" aria-controls="followingCalendar"
        aria-selected={!series} tabIndex={series ? -1 : 0} onClick={() => select('calendar')}>追更日历</button>
      <span class="following-count" aria-hidden="true">
        {series ? !loading && items.length + ' 季' : rows && visibleCount + ' 季'}
      </span>
    </div>

    <div id="followingSeries" role="tabpanel" aria-labelledby="following-series" hidden={!series}>
      {series && <div id="cinemaLibraryTable" class="following-list" role="list" aria-label="正在追更作品">
        {items.map((item, index) => {
          const date = airDate(item.next_air_date);
          const variety = item.variety || item.cat === '综艺';
          const season = seasonName(item.season);
          const label = date < today ? '排期' : variety ? '下期' : '播出';
          return <div key={`${item.media_type}-${item.id}-${item.season ?? ''}`} role="listitem">
            <button class="following-work" type="button"
              aria-label={['查看季集', item.title, season, date && label + ' ' + date].filter(Boolean).join(' · ')}
              onClick={() => openWork(item, `#cinemaLibraryTable > div:nth-child(${index + 1}) button`)}>
              <span class="record-thumb">{poster(item)}</span>
              <span class="following-info">
                <strong title={item.title}>{item.title}</strong>
                <span class="following-meta">
                  <span>{variety ? '综艺' : '剧集'}</span>
                  {season && <span>{season}</span>}
                  {!season && item.year && <span>{item.year}</span>}
                </span>
                {date && <time dateTime={date}>{label} {date}</time>}
              </span>
              <span class="following-open"><span>查看季集</span><Icon name="chevron" /></span>
            </button>
          </div>;
        })}
        {!items.length && <div class="cinema-grid-empty" role="status">
          <Icon name="tv" /><p>{loading ? '正在读取在看作品…' : '暂时没有追更中的剧集或综艺。'}</p>
        </div>}
      </div>}
    </div>
    <div id="followingCalendar" role="tabpanel" aria-labelledby="following-calendar" hidden={series}
      aria-busy={busy} tabIndex={0}>
      <div class="following-modes" role="group" aria-label="日历范围">
        <button type="button" class="button-secondary" aria-pressed={!calendarAll}
          onClick={() => updateCinemaFilters({ calendarAll: false })}>有效排期</button>
        <button type="button" class="button-secondary" aria-pressed={calendarAll}
          onClick={() => updateCinemaFilters({ calendarAll: true })}>全部日历</button>
      </div>
      {busy && !rows && <p class="loading-state" role="status">正在读取追更日历…</p>}
      {failed && <div role="alert" class="following-error">
        <span>{rows ? '刷新失败，仍显示上次的日历。' : '暂时无法读取追更日历。'}</span>
        <button type="button" class="button-secondary" onClick={loadCalendar}>重试</button>
      </div>}
      {!series && rows && <Calendar days={days} today={today} openWork={openWork} />}
    </div>
  </section>;
}
