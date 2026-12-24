import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { BASE } from '../../core/base';
import { usePageScope } from '../../core/hooks';
import { navigate, visitCinema } from '../../state/router';
import { cinemaVisit, updateCinemaFilters, type CinemaSection } from '../../state/cinemaHistory';
import { cinemaHeroVisible, maintainWork, playbackDock } from '../../state/workspace';
import { BusinessDialog } from '../../components/BusinessDialog';
import { Icon } from '../../components/Icons';
import { ResponsiveTable } from '../../components/ResponsiveTable';
import { LocalNotice, number, safePublicUrl, state } from '../settings/pageSupport';
import { useCinema, terminal, safeCinemaPlayUrl } from './useCinema';
import { PlaybackStatus } from './PlaybackStatus';
import { ProgrammeList, programmeLabel } from './ProgrammeList';
import { SourceIdentityPanel } from './SourceIdentityPanel';
import { formatDuration } from './quality';
import { InventoryMeta, QualityChip, QualityCountsChips, ShareFileTree, ShareProfileSummary } from './ShareProfile';
import type { CinemaItem, Episode, InspectionState, RawPanItem, Source } from './types';
export { safeCinemaPlayUrl } from './useCinema';

const inspectionLabels: Record<InspectionState, string> = {
  checking: '正在检查分享',
  matched: '已找到文件',
  missing: '没有匹配文件',
  dead: '分享已失效',
  zip_only: '仅压缩包',
  empty_media: '无视频文件',
  error: '检查失败',
  needs_resolution: '作品身份待确认',
  conflict: '作品信息有冲突',
  incomplete: '目录尚未读完',
};

const cannotPlay = (inspectionState?: InspectionState) =>
  ['missing', 'conflict', 'needs_resolution', 'incomplete', 'dead', 'zip_only', 'empty_media']
    .includes(inspectionState || '');

const SAFE_TMDB_POSTER = /^https:\/\/image\.tmdb\.org\/t\/p\/(?:w\d+|original)\/[A-Za-z0-9_-]+\.(?:jpe?g|png|webp|svg)$/;

function safePosterUrl(url?: string): string | undefined {
  return url && SAFE_TMDB_POSTER.test(url) ? url : undefined;
}

function itemPalette(item: CinemaItem | null, titleFallback?: string): number {
  const title = item?.title || titleFallback || '作品';
  let palette = item?.id || 0;
  for (const letter of title) palette = (palette * 31 + letter.codePointAt(0)!) >>> 0;
  return palette % 6;
}

interface StagingCalendarRow {
  id?: number;
  tmdb_id?: number;
  title: string;
  season?: number;
  next_air_date?: string;
  typical_air_hour?: number | null;
  is_user_watching?: boolean;
  lane?: string;
}

function PosterArtwork({ item, titleFallback }: { item: CinemaItem | null; titleFallback?: string }) {
  const [failedPoster, setFailedPoster] = useState<string | null>(null);
  const title = item?.title || titleFallback || '作品';
  const poster = safePosterUrl(item?.poster);
  const palette = itemPalette(item, titleFallback);
  return <span class={`cinema-artwork cinema-cover-${palette}`}>
    {poster && failedPoster !== poster ? <img src={poster} alt={title} loading="lazy" decoding="async"
      referrerPolicy="no-referrer" onError={() => setFailedPoster(poster)} />
      : <span class="cinema-cover-type cinema-poster-placeholder" aria-hidden="true">
        <small>{item?.media_type === 'tv' ? '剧集' : '电影'}</small>
        <strong class="cinema-cover-letter">{Array.from(title)[0]}</strong>
        <span class="cinema-cover-title">{title}</span>
      </span>}
  </span>;
}

function categoryMatch(item: CinemaItem, category: 'all' | 'movie' | 'tv' | 'variety'): boolean {
  if (category === 'all') return true;
  const isVariety = Boolean(item.variety || item.cat === '综艺');
  if (category === 'variety') return isVariety;
  if (category === 'movie') return item.media_type === 'movie' && !isVariety;
  return item.media_type === 'tv' && !isVariety;
}

function workTypeLabel(item: CinemaItem): string {
  if (item.variety || item.cat === '综艺') return '综艺';
  return item.media_type === 'tv' ? '剧集' : '电影';
}

function workSubtitle(item: CinemaItem): string {
  if (item.season) return `更新至第 ${item.season} 季`;
  if (item.next_air_date) return `下期 ${item.next_air_date}`;
  if (item.year) return `${item.year} · ${workTypeLabel(item)}`;
  return item.cat || workTypeLabel(item);
}

export default function CinemaPage() {
  const cinema = useCinema();
  const { request } = usePageScope();
  const dialogOrigin = useRef<HTMLElement | null>(null);
  const rawDialogOrigin = useRef<HTMLElement | null>(null);
  const searchDialogRef = useRef<HTMLDialogElement | null>(null);
  const searchOriginRef = useRef<HTMLElement | null>(null);
  const filesFocusPending = useRef(false);
  const replaceWasBusy = useRef(false);
  const {
    discovery, searchResults, searchMeta, rawPan, keyword, editKeyword, resetSearch, restoreSearch, cancelSearch,
    work, catalogue, selectedItem, variant, setVariant, canDeepSearch, deepSearched, sources, files, sourceLookup, sourceInspection,
    replacement, setReplacement, filesDialogOpen, setFilesDialogOpen,
    inspections, activeInspectionToken, batchInspectAvailable, batchBusy, onlyMatched, setOnlyMatched,
    inspectMoreSources, sortSourcesByQuality,
    inspectRaw, rawInspection, rawFilesDialogOpen, setRawFilesDialogOpen,
    reason, setReason, applySeason, setApplySeason, job, parked, loading, catalogueBusy, sourceBusy,
    actionBusy, activity, notice, searchNotice, sourceNotice, generation, browse, loadDiscovery, search, rawSearch,
    runCinemaSearch, loadCatalogue, choose, chooseEpisode, findSources, smartPlay, start, expand,
    subscribe, populateSeason, restoreTask, copyShare, preview,
  } = cinema;

  const scopeWork = work || { id: 0, media_type: 'movie' as const, variant: '' };
  const taskBusy = Boolean(job && !terminal(job));
  const blocked = actionBusy || taskBusy;
  const unavailable = !work || catalogueBusy || work.media_type === 'tv' && !work.episode;
  const version = generation.current;
  const seasonLock = catalogue?.season_lock;
  const programme = catalogue?.programme;
  const chosen = catalogue?.episodes.find(ep => ep.number === scopeWork.episode);
  const seasonLabel = scopeWork.season === 0 ? '特别篇' : `第 ${scopeWork.season || '—'} 季`;
  const partLabel = programme && chosen ? programmeLabel(chosen) : `第 ${scopeWork.episode || '—'} 集`;
  const lockTier = seasonLock?.preferred_tier;
  const lockLabel = lockTier && ['4k', '2k', '1080p', '720p', 'sd'].includes(lockTier)
    ? lockTier.toUpperCase() : '已锁源';
  const episodeSaved = (episode: Episode) => Boolean(episode.saved)
    || (episode.number === scopeWork.episode && sources.some(source => source.reuse_saved));
  const episodePending = (episode: Episode) =>
    !episodeSaved(episode) && (episode.in_library || episode.strm_state === 'pending');
  const hasLibraryEpisodes = catalogue?.episodes.some(episode => episodeSaved(episode) || episodePending(episode));

  const visit = cinemaVisit.value;
  const { section, search: searchOpen = false } = visit;
  const { categoryFilter, localFilter, sortBy, followingView } = visit.filters.value;
  const [calendarRows, setCalendarRows] = useState<StagingCalendarRow[] | null>(null);
  const [calendarLoading, setCalendarLoading] = useState(false);
  const [filesTab, setFilesTab] = useState<'matches' | 'tree'>('matches');
  const [heroPosterFailed, setHeroPosterFailed] = useState<string | null>(null);
  const [dockHidden, setDockHidden] = useState(false);

  const openSearchSheet = () => void visitCinema({ section, item: visit.item, search: true });
  const closeSearchSheet = () => { if (searchOpen) window.history.back(); };

  function openWork(item: CinemaItem, focus: string) {
    visit.focus = focus;
    if (searchOpen) visit.results = { keyword, items: searchResults, meta: searchMeta, message: searchNotice.text };
    void visitCinema({ section, item });
  }

  function changeKeyword(value: string) {
    visit.results = undefined;
    visit.focus = undefined;
    editKeyword(value);
  }

  useLayoutEffect(() => {
    const item = visit.item;
    if (item) {
      const matches = (target: typeof work) => target?.id === item.id
        && target.media_type === item.media_type
        && (item.season === undefined || target.season === item.season);
      if (!matches(work)) {
        if (parked && matches(parked.work)) restoreTask();
        else choose(item);
      }
    } else if (work) browse();
  }, [visit.item]);

  useLayoutEffect(() => {
    const dialog = searchDialogRef.current;
    if (!dialog) return;
    if (!searchOpen && visit.scrollY === undefined) window.scrollTo({ top: 0, behavior: 'instant' });
    if (searchOpen && !dialog.open) {
      if (visit.results) restoreSearch(visit.results);
      else if (searchNotice.tone === 'error') resetSearch();
      searchOriginRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      try {
        dialog.showModal?.();
      } catch {
        dialog.setAttribute('open', '');
      }
    } else if (!searchOpen && dialog.open) {
      cancelSearch();
      try {
        dialog.close?.();
      } catch {
        dialog.removeAttribute('open');
      }
      setRawFilesDialogOpen(false);
      if (!visit.item && searchOriginRef.current?.isConnected) searchOriginRef.current.focus({ preventScroll: true });
    }
    // Wait for the destination list or detail to mount before restoring focus and scroll.
    const focusFrame = requestAnimationFrame(() => {
      if (!dialog.isConnected || visit !== cinemaVisit.peek() || document.querySelector('dialog[open]:not(#cinemaSearchSheet)')) return;
      const origin = visit.focus && document.querySelector<HTMLElement>(visit.focus);
      if (searchOpen && dialog.open) {
        if (origin && dialog.contains(origin)) origin.focus({ preventScroll: true });
        else {
          const input = dialog.querySelector<HTMLInputElement>('#cinemaKeyword');
          input?.focus({ preventScroll: true });
          input?.select();
        }
        dialog.scrollTop = visit.sheetScroll ?? 0;
      } else if (origin) origin.focus({ preventScroll: true });
      if (visit.scrollY !== undefined) window.scrollTo({ top: visit.scrollY, behavior: 'instant' });
    });
    return () => cancelAnimationFrame(focusFrame);
  }, [visit]);

  useLayoutEffect(() => {
    if (work && !searchOpen) document.getElementById('workspaceHeading')?.focus({ preventScroll: true });
  }, [Boolean(work)]);

  useEffect(() => { setFilesTab('matches'); }, [activeInspectionToken, filesDialogOpen]);

  const heroVisible = !work && section === 'today';
  useLayoutEffect(() => {
    cinemaHeroVisible.value = heroVisible;
    return () => { cinemaHeroVisible.value = false; };
  }, [heroVisible]);
  useEffect(() => {
    if (section !== 'following' || followingView !== 'calendar' || calendarRows !== null) return;
    let active = true;
    setCalendarLoading(true);
    void request<{ calendar?: StagingCalendarRow[] }>('/api/admin/staging', { sequenceKey: 'cinema-calendar' })
      .then((res) => { if (active) setCalendarRows(res.calendar || []); })
      .catch(() => { if (active) setCalendarRows([]); })
      .finally(() => { if (active) setCalendarLoading(false); });
    return () => { active = false; };
  }, [section, followingView]);

  useEffect(() => {
    if (filesDialogOpen) filesFocusPending.current = true;
    else if (filesFocusPending.current && !actionBusy) {
      filesFocusPending.current = false;
      if (document.activeElement === document.body && dialogOrigin.current?.isConnected) {
        dialogOrigin.current.focus({ preventScroll: true });
      }
    }
  }, [filesDialogOpen, actionBusy]);

  useEffect(() => {
    if (!replacement) {
      replaceWasBusy.current = false;
      return;
    }
    if (actionBusy) replaceWasBusy.current = true;
    else if (replaceWasBusy.current) {
      replaceWasBusy.current = false;
      document.getElementById('cinemaReplace')?.focus({ preventScroll: true });
    }
  }, [replacement, actionBusy]);

  useEffect(() => {
    if (!job && !activity) {
      playbackDock.value = null;
      return;
    }
    if (dockHidden) {
      playbackDock.value = null;
      return;
    }
    const statusText = activity
      ? activity.phase === 'searching' ? '正在检索片源' : '正在提交任务'
      : state(job?.data?.state || 'queued');
    playbackDock.value = {
      title: selectedItem?.title || job?.title || '点播任务',
      subtitle: scopeWork.media_type === 'tv' ? `${seasonLabel} · ${partLabel}` : '全片点播',
      status: statusText,
      poster: safePosterUrl(selectedItem?.poster),
      mediaType: scopeWork.media_type,
      jellyfinUrl: safePublicUrl(job?.data?.jellyfin_url),
      playUrl: job?.data?.play_url ? safeCinemaPlayUrl(job.data.play_url, BASE) : null,
      running: Boolean(activity || (job && !terminal(job))),
      failed: job?.data?.state === 'failed',
      onPrimary: () => {
        if (job?.data?.jellyfin_url && safePublicUrl(job.data.jellyfin_url)) {
          window.open(safePublicUrl(job.data.jellyfin_url)!, '_blank', 'noopener,noreferrer');
          return;
        }
        if (job?.data?.play_url && safeCinemaPlayUrl(job.data.play_url, BASE)) {
          preview();
          return;
        }
        if (parked && !work) openWork(parked.catalogue.item, '#cinemaBackgroundTask button');
        else if (work) document.getElementById('cinemaPlaybackStatus')?.scrollIntoView({ behavior: 'smooth' });
      },
      onDismiss: () => setDockHidden(true),
    };
  }, [job, activity, selectedItem?.title, selectedItem?.poster, scopeWork.season, scopeWork.episode, dockHidden, work, parked]);

  useEffect(() => {
    if (job?.id || activity) setDockHidden(false);
  }, [job?.id, Boolean(activity)]);

  const candidateRows = sources.filter(row => !row.reuse_saved);
  const stateOf = (row: Source) => inspections[row.token]?.state || row.inspection_state;
  const inspectedRows = candidateRows.filter(row => stateOf(row) && stateOf(row) !== 'checking');
  const matchedCount = inspectedRows.filter(row => stateOf(row) === 'matched').length;
  const unavailableCount = inspectedRows.filter(row => cannotPlay(stateOf(row))).length;
  const uncheckedCount = candidateRows.filter(row => !stateOf(row)).length;
  const inventoryCount = (tier: '4k' | '1080p') => candidateRows.reduce((sum, row) =>
    sum + ((inspections[row.token]?.summary || row.summary)?.quality_counts?.[tier] || 0), 0);
  const treeCount = sourceInspection?.tree?.reduce((sum, group) => sum + group.files.length, 0) || 0;

  function renderSourcesTable(rows: Source[], insideFile = false, tableId?: string) {
    return <ResponsiveTable<Source> id={tableId} rows={rows} rowKey={row => row.token}
      rowClass={() => 'cinema-source'}
      empty={insideFile ? '没有匹配当前作品和季集的文件。' : '当前搜索范围尚未确认有源。'}
      columns={[
        {
          key: 'name', label: '资源名称',
          render: row => <div class="source-identity">
            <div class="source-tags">
              <QualityChip quality={row.quality} reuseSaved={row.reuse_saved} />
              {(row.sources || []).map(name => <span key={name} class="chip source-node">{name}</span>)}
              {row.season_locked && !row.sources?.includes('本季锁源') && <span class="chip source-node">本季锁源</span>}
              {row.reuse_saved && <span class="chip done">已保存</span>}
            </div>
            <strong title={row.name}>{row.name}</strong>
            {insideFile ? <>
              {row.path && <small class="muted source-file-path">{row.path}</small>}
              {formatDuration(row.duration) && <small class="muted">{formatDuration(row.duration)}</small>}
            </> : <InventoryMeta summary={inspections[row.token]?.summary || row.summary} />}
            {row.ai_reason && <small class="muted">AI: {row.ai_reason}</small>}
          </div>
        },
        {
          key: 'size', label: '大小',
          render: row => row.size ? `${number(row.size / 1073741824, 2)} GiB` : '未报告'
        },
        {
          key: 'inspection',
          label: '包内检查',
          render: row => {
            const inspection = !insideFile ? stateOf(row) : undefined;
            const label = insideFile ? '找到当前集文件' : inspection === 'checking' ? '正在检查分享'
              : inspection === 'matched'
                ? `找到 ${inspections[row.token]?.matchCount ?? row.match_count ?? row.summary?.match_count ?? 0} 个文件`
                : inspection ? inspectionLabels[inspection] : '尚未检查';
            const tone = insideFile || inspection === 'matched' ? 'found'
              : cannotPlay(inspection) ? 'no_source' : inspection === 'error' ? 'error'
                : inspection === 'checking' ? 'searching' : 'unknown';
            return <span class={'chip ' + tone}>{label}</span>;
          }
        },
        {
          key: 'actions',
          label: '操作',
          render: row => {
            const shareHref = safePublicUrl(row.share_url);
            const inspectedWithoutMatch = !insideFile && cannotPlay(stateOf(row));
            return <div class="row-actions">
              <button type="button" class="button-secondary source-play" disabled={blocked || sourceBusy || inspectedWithoutMatch}
                title={inspectedWithoutMatch ? `${inspectionLabels[stateOf(row)!]}，无法点播当前作品和季集` : undefined}
                onClick={() => { if (insideFile) setFilesDialogOpen(false); void start(row, version); }}>
                <Icon name="play" />{row.reuse_saved ? '播放已存文件' : '点播此源'}
              </button>
              {!row.reuse_saved && !insideFile && <button type="button" class="button-ghost"
                disabled={sourceBusy || blocked}
                onClick={event => {
                  dialogOrigin.current = event.currentTarget;
                  event.currentTarget.focus();
                  void expand(row, version);
                }}
                aria-label="检查包内文件">查包内</button>}
              {!row.reuse_saved && <details class="source-more"><summary aria-label="更多操作">更多</summary>
                <div class="source-more-actions">{shareHref && <button type="button" class="button-ghost"
                  onClick={() => void copyShare(shareHref)}><Icon name="copy" />复制链接</button>}
                <button type="button" class="button-ghost" disabled={blocked || sourceBusy}
                  onClick={event => {
                    dialogOrigin.current = insideFile
                      ? document.getElementById('cinemaSourcesButton')
                      : event.currentTarget;
                    event.currentTarget.focus();
                    if (insideFile) setFilesDialogOpen(false);
                    setReplacement(row);
                  }}>换用此源</button>
                {!insideFile && scopeWork.media_type === 'tv' && !cannotPlay(stateOf(row)) && <button
                  type="button" class="button-ghost" disabled={blocked || sourceBusy}
                  onClick={() => void populateSeason(row, version)}>仅入库本季占位</button>}</div>
              </details>}
            </div>;
          }
        }
      ]} />;
  }

  function renderPosterGrid(items: CinemaItem[], emptyText: string, gridId: string, landscapeShelf = false) {
    const gridClass = landscapeShelf ? 'cinema-shelf-grid' : 'cinema-poster-grid';
    const cardClass = landscapeShelf ? 'cinema-tile-card' : 'cinema-poster-card';
    const visualClass = landscapeShelf ? 'cinema-tile-visual' : 'cinema-poster-visual';
    return <div id={gridId} class={gridClass} role="list"
      aria-label={gridId === 'cinemaSearchTable' ? '作品搜索结果' : '影院作品'}>
      {items.map((item, index) => {
        const saved = (discovery?.saved || []).some(entry => entry.id === item.id && entry.media_type === item.media_type);
        const rating = typeof item.rating === 'number' && item.rating > 0 ? item.rating.toFixed(1) : '';
        const caption = item.season
          ? `第 ${item.season} 季`
          : workTypeLabel(item);
        return <article class={cardClass} role="listitem" key={`${item.media_type}-${item.id}-${item.season ?? ''}`}>
          <button type="button" class="cinema-item" data-id={String(item.id)}
            aria-label={item.season ? item.title + ' ' + caption : item.title}
            title={item.title} onClick={() => openWork(item, `#${gridId} > article:nth-child(${index + 1}) button`)}>
            <span class={visualClass}>
              <PosterArtwork item={item} />
              {rating && <span class="cinema-poster-rating"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
                <path d="m12 3 2.8 5.7 6.3.9-4.55 4.43 1.07 6.27L12 17.34l-5.62 2.96 1.07-6.27L2.9 9.6l6.3-.9L12 3Z" />
              </svg>{rating}</span>}
              {saved && <span class="cinema-poster-saved"><Icon name="check" />已保存</span>}
              {landscapeShelf && <span class="cinema-tile-spot">{caption} · {item.year || '更新中'}</span>}
            </span>
            <strong class="cinema-item-title">{item.title}</strong>
            <span class="cinema-item-meta">
              {landscapeShelf ? workSubtitle(item) : `${item.year || item.cat || '年份待确认'} · ${caption}`}
            </span>
          </button>
        </article>;
      })}
      {!items.length && <div class="cinema-grid-empty" role="status"><Icon name="film" /><p>{emptyText}</p></div>}
    </div>;
  }

  const dedupe = (list: CinemaItem[]) =>
    list.filter((item, index, arr) => arr.findIndex(other => other.id === item.id && other.media_type === item.media_type) === index);

  const watchingItems = dedupe(discovery?.watching || []);
  const savedItems = dedupe(discovery?.saved || []);
  const trendingItems = dedupe(discovery?.trending || []);
  const todayItems = dedupe([...watchingItems, ...savedItems]);
  const followingItems = dedupe([
    ...watchingItems,
    ...savedItems.filter(item => item.media_type === 'tv' || item.variety || item.cat === '综艺'),
  ]);
  const featured = watchingItems[0] || savedItems[0] || trendingItems[0] || null;
  const heroPoster = safePosterUrl(featured?.poster);
  const heroPalette = itemPalette(featured, '客厅影院');

  const libraryBase = section === 'discover' ? trendingItems : savedItems.length ? savedItems : todayItems;
  const normalizedQuery = localFilter.trim().toLowerCase();
  const filteredLibrary = libraryBase
    .filter(item => categoryMatch(item, categoryFilter))
    .filter(item => !normalizedQuery || item.title.toLowerCase().includes(normalizedQuery));
  const sortedLibrary = [...filteredLibrary].sort((a, b) => {
    if (sortBy === 'year') return Number(b.year || 0) - Number(a.year || 0);
    if (sortBy === 'title') return a.title.localeCompare(b.title, 'zh-Hans-CN');
    return 0;
  });

  const allLocalCatalog = dedupe([...watchingItems, ...savedItems, ...trendingItems]);
  const kwLower = keyword.trim().toLowerCase();
  const quickMatches = kwLower
    ? allLocalCatalog.filter(item => item.title.toLowerCase().includes(kwLower)).slice(0, 8)
    : allLocalCatalog.slice(0, 6);

  const switchSection = (next: CinemaSection) => void visitCinema({ section: next });

  const categoryTabs: Array<{ key: 'all' | 'movie' | 'tv' | 'variety'; label: string }> = [
    { key: 'all', label: '全部' },
    { key: 'movie', label: '电影' },
    { key: 'tv', label: '剧集' },
    { key: 'variety', label: '综艺' },
  ];

  const renderHero = () => <section class={'cinema-hero cinema-cover-' + heroPalette} aria-label="影院精选">
    <div class="cinema-hero-backdrop" aria-hidden="true">
      {heroPoster && heroPosterFailed !== heroPoster
        ? <img class="cinema-hero-img" src={heroPoster} alt="" loading="eager" decoding="async"
          referrerPolicy="no-referrer" onError={() => setHeroPosterFailed(heroPoster)} />
        : <div class="cinema-hero-ambient" />}
      <span class="cinema-hero-scrim" />
    </div>
    <div class="cinema-hero-feature">
      <p class="cinema-kicker">
        <i aria-hidden="true" />
        <span>{featured ? (featured.season ? `今晚更新 —— 第 ${featured.season} 季` : '影院精选 —— ') : '客厅影院 —— '}</span>
        {featured ? `${workTypeLabel(featured)} · ${featured.year || '更新中'}` : '欢迎入座'}
      </p>
      <h1 class="cinema-hero-title">{featured?.title || '把今晚留给好故事'}</h1>
      <p class="cinema-hero-overview">{featured?.overview || '从片库和热门发现中挑一部作品，核对季集与清晰度后立刻开始点播。'}</p>
      <div class="cinema-hero-actions">
        {featured && <button type="button" class="button button-primary"
          onClick={() => openWork(featured, '.cinema-hero-actions .button-primary')}>
          <Icon name="play" />{featured.season ? '立即点播' : '立即播放'}
        </button>}
        <button type="button" class="button cinema-glass-button"
          onClick={() => featured ? openWork(featured, '.cinema-hero-actions .cinema-glass-button') : openSearchSheet()}>
          <Icon name="launcher" />{featured ? '选集 / 详情' : '搜索作品'}
        </button>
        <button id="cinemaRefresh" type="button" class="button-ghost cinema-hero-refresh"
          disabled={loading} onClick={() => void loadDiscovery()} aria-label="刷新片库">
          <Icon name="refresh" class={loading ? 'is-spinning' : undefined} />
          <span>刷新</span>
        </button>
      </div>
    </div>
  </section>;

  return <div class={'stack cinema-page' + (heroVisible ? ' is-today-stage' : '')}>
    <LocalNotice id="cinemaMessage" value={
      work && notice.tone !== 'error' || notice.text === '选择作品，或输入片名开始查找。' ? { text: '' } : notice
    } />

    {parked && !job && <aside id="cinemaBackgroundTask" class="inset cinema-parked-task">
      <div>
        <strong>正在处理：《{parked.job.title}》</strong>
        <p class="quiet">{parked.job.message}</p>
      </div>
      <div class="toolbar">
        <button type="button" class="button-secondary"
          onClick={() => openWork(parked.catalogue.item, '#cinemaBackgroundTask button')}>恢复作品与任务</button>
        <button type="button" class="button-ghost" onClick={() => void navigate('#transfers')}>查看转存任务</button>
      </div>
    </aside>}

    {!work && <>
      {heroVisible && renderHero()}

      {section !== 'today' && <div class="cinema-browse-header">
        <div class="cinema-page-head">
          <div>
            <h1>{section === 'discover' ? '热门发现' : section === 'following' ? '我的追更' : '我的片库'}</h1>
            <p class="quiet">{section === 'discover'
              ? '浏览作品，查看详情后即可查找片源。'
              : section === 'following'
                ? '今天有什么更新，缺哪一集，都在这里。'
                : '电影、剧集和综艺放在一起，追更与片库随时可找。'}</p>
          </div>
          <div class="toolbar">
            {section === 'following'
              ? <button type="button" class="button-secondary" onClick={() => void navigate('#staging')}>待上架与日历</button>
              : <button type="button" class="button-secondary" onClick={openSearchSheet}>
                <Icon name="search" />搜索作品
              </button>}
            <button id="cinemaRefresh" type="button" class="button-ghost" disabled={loading}
              onClick={() => void loadDiscovery()} aria-label="刷新片库">
              <Icon name="refresh" class={loading ? 'is-spinning' : undefined} />
            </button>
          </div>
        </div>
      </div>}

      <div id="cinemaBrowseControls" class="cinema-browse-controls list-filter-bar"
        hidden={section === 'today' || section === 'following'}>
        <label class="field cinema-local-filter">
          <span class="screen-reader-only">筛选片名</span>
          <input id="cinemaLocalFilter" type="search" placeholder="筛选片名" value={localFilter}
            onInput={event => updateCinemaFilters({ localFilter: event.currentTarget.value })} />
        </label>
        <div class="library-toolbar">
          <div id="cinemaLibraryTabs" class="cinema-library-tabs" role="tablist" aria-label="片库分类">
            {categoryTabs.map(tab => <button key={tab.key} id={`cinemaTab-${tab.key}`} type="button" role="tab"
              aria-selected={categoryFilter === tab.key} onClick={() => updateCinemaFilters({ categoryFilter: tab.key })}>
              {tab.label}
            </button>)}
          </div>
          <div class="library-sort">
            <span class="cinema-count quiet">{sortedLibrary.length} / {libraryBase.length} 部作品</span>
            <label class="field">
              <span class="quiet">排序</span>
              <select aria-label="排序方式" value={sortBy}
                onChange={event => updateCinemaFilters({ sortBy: event.currentTarget.value as typeof sortBy })}>
                <option value="default">最新入库</option>
                <option value="year">年份</option>
                <option value="title">片名</option>
              </select>
            </label>
          </div>
        </div>
      </div>

      <div id="cinemaGroups" aria-busy={loading}>
        {loading && <div class="cinema-loading" role="status">
          <span class="loading-line" /><span class="loading-line" /><span class="loading-line" />
          <span class="muted">正在读取片目…</span>
        </div>}

        {section === 'today' && <>
          <section class="cinema-shelf" aria-label="你在追的剧">
            <div class="cinema-shelf-heading">
              <h2>你在追的剧</h2>
              <button type="button" class="cinema-shelf-link" onClick={() => switchSection('following')}>
                全部追更<Icon name="chevron" />
              </button>
            </div>
            {renderPosterGrid(todayItems, '订阅或保存作品后，在这里继续追看。', 'cinemaLibraryTable', true)}
          </section>

          <section class="cinema-shelf" aria-label="今晚换个口味">
            <div class="cinema-shelf-heading">
              <h2>今晚换个口味</h2>
              <button type="button" class="cinema-shelf-link" onClick={() => switchSection('discover')}>
                全部作品<Icon name="chevron" />
              </button>
            </div>
            {renderPosterGrid(trendingItems, discovery?.trending_error || '暂无热门片目，试试搜索想看的作品。', 'cinemaTrendingTable', true)}
          </section>
          {discovery?.trending_error && <p class="muted cinema-trending-hint">{discovery.trending_error}</p>}
        </>}

        {(section === 'library' || section === 'discover') && <section class="cinema-library-section">
          {renderPosterGrid(sortedLibrary,
            section === 'discover' ? (discovery?.trending_error || '暂无热门片目，可点击「搜索作品」查找。')
              : '没有符合筛选条件的作品，尝试清空筛选或搜索网盘。',
            'cinemaLibraryTable', false)}
        </section>}

        {section === 'following' && <section class="cinema-following-section stack">
          <div class="subtabs cinema-following-tabs" role="tablist" aria-label="追更视图">
            <button type="button" role="tab" aria-selected={followingView === 'series'}
              onClick={() => updateCinemaFilters({ followingView: 'series' })}>在看作品</button>
            <button type="button" role="tab" aria-selected={followingView === 'calendar'}
              onClick={() => updateCinemaFilters({ followingView: 'calendar' })}>一周安排</button>
          </div>
          {followingView === 'series' ? <div id="cinemaLibraryTable" class="record-list" role="list" aria-label="正在追更作品">
            {followingItems.map((item, index) => <div key={`${item.media_type}-${item.id}`} class="record-row" role="listitem">
              <span class="record-thumb">
                <PosterArtwork item={item} />
              </span>
              <div class="record-main">
                <strong>{item.title}</strong>
                <div class="record-meta">
                  <span class="chip watching">{item.variety || item.cat === '综艺' ? '综艺' : '在看'}</span>
                  <span class="quiet">{item.season ? `第 ${item.season} 季` : '剧集'}</span>
                  {item.next_air_date && <span class="quiet">下期 {item.next_air_date}</span>}
                  <span class="quiet">自动检查已开启</span>
                </div>
              </div>
              <div class="record-actions">
                <button type="button" class="button-secondary"
                  onClick={() => openWork(item, `#cinemaLibraryTable > .record-row:nth-child(${index + 1}) button`)}>查看季集</button>
                <button type="button" class="button-ghost" onClick={() => void navigate('#staging')}>追更设置</button>
              </div>
            </div>)}
            {!followingItems.length && <div class="cinema-grid-empty" role="status">
              <Icon name="tv" /><p>暂时没有追更中的剧集或综艺。</p>
            </div>}
          </div> : <div class="record-list" aria-label="追更日历安排">
            {calendarLoading && <p class="loading-state" role="status">正在读取追更日历…</p>}
            {(calendarRows || []).map((row, idx) => <div key={`${row.title}-${idx}`} class="record-row">
              <div class="record-main">
                <strong>{row.title}{row.season ? ` · 第 ${row.season} 季` : ''}</strong>
                <div class="record-meta">
                  <span class={'chip ' + (row.is_user_watching ? 'watching' : 'unknown')}>
                    {row.is_user_watching ? '在看优先' : '按日历检查'}
                  </span>
                  <span class="quiet">{row.next_air_date || '待确认'}</span>
                  {row.typical_air_hour != null && <span class="quiet">
                    {String(row.typical_air_hour).padStart(2, '0')}:00
                  </span>}
                </div>
              </div>
              <div class="record-actions">
                <button type="button" class="button-secondary" onClick={() => void navigate('#staging')}>查看日历</button>
              </div>
            </div>)}
            {!calendarLoading && calendarRows && !calendarRows.length && <p class="muted">目前没有追更日程安排。</p>}
          </div>}
        </section>}
      </div>
    </>}

    <dialog ref={searchDialogRef} id="cinemaSearchSheet" class="search-sheet-dialog"
      aria-labelledby="cinemaSearchTitle"
      onCancel={event => { event.preventDefault(); closeSearchSheet(); }}
      onClick={event => { if (event.target === searchDialogRef.current) closeSearchSheet(); }}>
      <div class="search-sheet-surface">
        <div class="dialog-header">
          <h2 id="cinemaSearchTitle">搜索作品</h2>
          <button type="button" class="icon-button" aria-label="关闭搜索" onClick={closeSearchSheet}>
            <Icon name="close" />
          </button>
        </div>
        <form id="cinemaSearch" class="search-sheet-form" onSubmit={search}>
          <label class="field cinema-search-field">
            <span class="screen-reader-only">电影或剧集名称</span>
            <Icon name="search" />
            <input id="cinemaKeyword" type="search" required maxLength={100}
              placeholder="片名，可加 S02E07" autoComplete="off"
              value={keyword} onInput={event => changeKeyword(event.currentTarget.value)} />
          </label>
          <button type="submit" class="button button-primary" disabled={loading} aria-busy={loading}>
            {loading ? '查找中' : '搜索'}
          </button>
        </form>
        <div class="search-sheet-modes">
          <button id="cinemaSmartSearch" type="button" class="button-secondary"
            disabled={loading || !keyword.trim()} onClick={() => void runCinemaSearch(true)}>AI 扩搜</button>
          <button id="cinemaRawSearch" type="button" class="button-secondary"
            disabled={loading || !keyword.trim()} onClick={() => void rawSearch()}>直搜网盘</button>
          {(keyword.trim() || searchResults !== null || rawPan !== null || searchNotice.text) && <button
            id="cinemaClearSearch" type="button" class="button-ghost"
            onClick={() => {
              changeKeyword('');
              closeSearchSheet();
              if (!discovery) void loadDiscovery();
            }}><Icon name="close" />清除搜索</button>}
        </div>

        <LocalNotice id="cinemaSearchMessage" value={searchNotice} />

        {searchMeta?.corrected_query && <div id="cinemaCorrectionNotice" class="notice">
          <strong>{searchMeta.correction_source === 'ai' ? 'AI 智能纠错' : '拼音相近匹配'}：</strong>
          <span>将「{searchMeta.original_query}」自动识别为「{searchMeta.corrected_query}」</span>
          {searchMeta.reason && <span> · {searchMeta.reason}</span>}
        </div>}

        {!loading && searchNotice.tone !== 'error' && (searchOpen || searchResults !== null || rawPan !== null) && <div class="search-sheet-results">
          {rawPan !== null ? <section id="cinemaRawResults" class="stack">
            <h3 class="quiet">网盘直搜结果（{rawPan.items.length} 条）</h3>
            <ResponsiveTable<RawPanItem> id="cinemaRawTable" rows={rawPan.items}
              rowKey={entry => entry.share_url + entry.name}
              empty="网盘直搜暂未找到相关分享，可更换关键词或检查搜索源活性。"
              columns={[
                { key: 'name', label: '资源名称', render: entry => <strong>{entry.name}</strong> },
                {
                  key: 'quality', label: '画质',
                  render: entry => <div class="source-inventory-meta">
                    <QualityChip quality={entry.quality} fullLabel />
                    {entry.summary && <QualityCountsChips counts={entry.summary.quality_counts} />}
                    {entry.inspection_state && <small class="muted">{inspectionLabels[entry.inspection_state]}</small>}
                  </div>
                },
                { key: 'sources', label: '来源', render: entry => entry.sources?.join(' / ') || '—' },
                { key: 'published', label: '发布时间', render: entry => entry.published_at || '—' },
                {
                  key: 'actions', label: '操作',
                  render: entry => {
                    const href = safePublicUrl(entry.share_url);
                    return <div class="row-actions">
                      {href && <><a class="button button-secondary" href={href} target="_blank" rel="noopener noreferrer">
                        <Icon name="external" />打开网盘链接</a>
                      <button type="button" class="button-secondary" onClick={() => void copyShare(href)}>
                        <Icon name="copy" />复制链接</button></>}
                      {entry.token && <button type="button" class="button-secondary" aria-label="检查网盘分享包内文件"
                        onClick={event => {
                          rawDialogOrigin.current = event.currentTarget;
                          event.currentTarget.focus();
                          void inspectRaw(entry);
                        }}>查包内</button>}
                    </div>;
                  }
                }
              ]} />
          </section> : searchResults !== null ? <section class="stack">
            <h3 class="quiet">搜索结果（{searchResults.length}）</h3>
            {renderPosterGrid(searchResults, '没有匹配的作品，可尝试「AI 扩搜」或「直搜网盘」。', 'cinemaSearchTable', false)}
          </section> : <section class="stack">
            <h3 class="quiet">{kwLower ? '站内匹配作品' : '最近片目'}</h3>
            <div class="search-quick-list">
              {quickMatches.map((item, index) => <button key={`${item.media_type}-${item.id}`} type="button"
                class="search-quick-row" onClick={() => openWork(item, `.search-quick-row:nth-child(${index + 1})`)}>
                <span class="record-thumb"><PosterArtwork item={item} /></span>
                <span class="search-quick-meta">
                  <strong>{item.title}</strong>
                  <small class="quiet">{item.year || '更新中'} · {workTypeLabel(item)}</small>
                </span>
                <Icon name="chevron" />
              </button>)}
              {!quickMatches.length && <p class="quiet">输入片名按回车搜索全库，或使用「AI 扩搜 / 直搜网盘」。</p>}
            </div>
          </section>}
        </div>}
      </div>
    </dialog>

    <section id="cinemaWork" class="stack cinema-work-stage" hidden={!work}>
      <div class="cinema-workspace">
        <section class="stack cinema-selection" aria-busy={catalogueBusy}>
          <div class="cinema-detail-hero">
            <div class="cinema-detail-header">
              <figure id="cinemaPoster" class="cinema-poster-frame">
                <PosterArtwork item={selectedItem} titleFallback={catalogue?.item.title} />
              </figure>
              <div class="cinema-detail-summary">
                <div id="cinemaMeta" class="cinema-meta">
                  <span class="chip">{programme ? '综艺' : scopeWork.media_type === 'tv' ? '剧集' : '电影'}</span>
                  <span class="chip">{selectedItem?.year || '年份待确认'}</span>
                  <span class="chip">{scopeWork.media_type === 'tv' ? `${seasonLabel} · ${partLabel}` : '全片'}</span>
                  <span class="chip">{variant || '标准版本'}</span>
                </div>
                <h1 id="cinemaTitle">
                  <span id="cinemaCurrentTitle">{selectedItem?.title || '正在读取作品…'}</span>
                </h1>
                <p id="cinemaOverview" class="quiet">{selectedItem?.overview || '暂无作品简介。'}</p>
                <div class="cinema-primary-action">
                  <div class="toolbar">
                    <button id="cinemaSmart" type="button"
                      class={job?.data && ['ready', 'preserved'].includes(job.data.state) ? 'button-secondary' : 'button button-primary'}
                      disabled={unavailable || blocked} aria-busy={activity?.kind === 'smart'}
                      onClick={() => void smartPlay()}>
                      <Icon name={activity?.kind === 'smart' ? 'refresh' : 'play'}
                        class={activity?.kind === 'smart' ? 'is-spinning' : undefined} />
                      {activity?.kind === 'smart' ? activity.phase === 'searching' ? '正在检索片源…' : '正在提交任务…'
                        : taskBusy ? '正在准备播放…' : '一键智能点播'}
                    </button>
                    <button id="cinemaSourcesButton" type="button" class="button-secondary"
                      disabled={unavailable || blocked} aria-busy={activity?.kind === 'sources'}
                      onClick={() => void findSources()}>
                      <Icon name="search" />{activity?.kind === 'sources' ? '正在查找…' : '手动查源'}
                    </button>
                  </div>
                  <p class="quiet">优先检索并核验当前季集文件，准备就绪后即可选择播放器观看。</p>
                </div>
              </div>
            </div>
            <div class="toolbar cinema-secondary-actions">
              {programme && Boolean(work?.season) && <label class="field programme-follow">追更范围
                <select value={cinema.follow} disabled={blocked || catalogueBusy}
                  onChange={event => cinema.setFollow(event.currentTarget.value as typeof cinema.follow)}>
                  <option value="main">仅正片</option>
                  <option value="bonus">正片和加更</option>
                  <option value="all">全部内容</option>
                </select>
              </label>}
              <button id="cinemaSubscribe" type="button" class="button-secondary"
                hidden={scopeWork.media_type !== 'tv' || Boolean(programme && !scopeWork.season)}
                disabled={unavailable || blocked} aria-busy={activity?.kind === 'subscribe'}
                onClick={() => void subscribe()}>
                {activity?.kind === 'subscribe' ? '正在订阅…' : programme?.subscribed ? '更新追更' : '加入追更'}
              </button>
              <button id="cinemaMaintain" type="button" class="button-ghost"
                onClick={() => void maintainWork(selectedItem?.title || '')}>作品维护</button>
            </div>
          </div>

          <div class="cinema-section-block stack">
            <div class="section-head">
              <h2>{programme ? '选择期数' : '选择季集'}</h2>
              {programme && work && Boolean(work.season)
                ? <button type="button" class="button-secondary"
                  disabled={blocked || catalogueBusy || Boolean(cinema.playerUrl)}
                  onClick={() => void loadCatalogue(work, undefined, true)}>
                  {catalogueBusy ? '正在核对…' : '检查新一期'}
                </button>
                : <span class="quiet">{catalogueBusy ? '正在读取季集…' : '仅处理当前选定的文件'}</span>}
            </div>
            <div class="toolbar cinema-scope list-filter-bar">
              <label id="cinemaSeasonLabel" class="field" hidden={scopeWork.media_type !== 'tv'}>选择季
                <select id="cinemaSeason" disabled={catalogueBusy} value={String(scopeWork.season ?? '')}
                  onChange={event => void loadCatalogue({ ...scopeWork, season: Number(event.currentTarget.value) })}>
                  {(catalogue?.seasons || []).map(season => <option key={season.number} value={String(season.number)}>
                    {season.name || `第 ${season.number} 季`}</option>)}
                </select>
              </label>
              <label class="field">版本
                <select id="cinemaVariant" disabled={catalogueBusy} value={variant}
                  onChange={event => {
                    const next = event.currentTarget.value;
                    setVariant(next);
                    void loadCatalogue({ ...scopeWork, variant: next });
                  }}>
                  {[['', '标准版本'], ['sdr', 'SDR'], ['dubbed', '国语'], ['hdr', 'HDR'], ['remux', 'REMUX']].map(
                    ([value, label]) => <option value={value} key={value}>{label}</option>)}
                </select>
              </label>
            </div>

            {scopeWork.media_type === 'tv' && seasonLock && (seasonLock.has_lock || (seasonLock.library_episodes ?? 0) > 0) &&
              <div id="cinemaSeasonLock" class="cinema-season-lock inset">
                <div class="cinema-season-lock-summary">
                  <span class="chip cinema-season-tier" title={seasonLock.quality_label}>{lockLabel}</span>
                  <span>已入库 {seasonLock.library_episodes ?? 0}/
                    {seasonLock.aired_episodes ?? catalogue?.episodes.filter(ep => ep.aired).length ?? 0}
                    {programme ? ' 段' : ' 集'} · 已转存 {seasonLock.saved_episodes ?? 0}{programme ? ' 段' : ' 集'}
                  </span>
                </div>
                {(seasonLock.share_title || seasonLock.dir_prefix) && <p class="cinema-season-origin"
                  title={[seasonLock.share_title, seasonLock.dir_prefix].filter(Boolean).join(' · ')}>
                  {[seasonLock.share_title, seasonLock.dir_prefix].filter(Boolean).join(' · ')}
                </p>}
                <p class="quiet">{programme
                  ? '仅转存选中的视频。花絮和加更分开记录。'
                  : '仅转存播放集，其余已入库集为 0 空间占位，后续集优先沿用同源同画质。'}</p>
              </div>}

            {hasLibraryEpisodes && <div class="cinema-episode-legend" aria-label="集数状态图例">
              <span class="legend-saved">已转存</span>
              <span class="legend-pending">已入库占位</span>
              <span class="legend-none">未入库</span>
            </div>}

            {programme && catalogue && !catalogueBusy ? <ProgrammeList
              catalogue={catalogue} programme={programme} current={scopeWork.episode}
              saved={episodeSaved} pending={episodePending} onChoose={chooseEpisode}
            /> : <div id="cinemaEpisodes" class="episode-list" aria-label="选择播放集数">
              {(catalogueBusy ? [] : catalogue?.episodes || []).map(episode => {
                const isSaved = episodeSaved(episode);
                const isPending = episodePending(episode);
                const epState = !episode.aired ? '尚未播出' : isSaved ? '已转存' : isPending ? '已入库待点播' : '';
                return <button key={episode.number} type="button"
                  disabled={!episode.aired || catalogueBusy}
                  aria-pressed={episode.number === scopeWork.episode}
                  aria-label={`第 ${episode.number} 集 ${episode.name || ''}${epState ? ` ${epState}` : ''}`}
                  class={isSaved ? 'episode-saved' : isPending ? 'episode-in-library' : ''}
                  title={`${episode.name || `第 ${episode.number} 集`} · ${epState || '未入库'}`}
                  onClick={() => chooseEpisode(episode)}>{episode.number}</button>;
              })}
            </div>}
            <LocalNotice id="cinemaSourceMessage" value={sourceNotice} />
          </div>
        </section>

        <div class="cinema-playback-column">
          <PlaybackStatus cinema={cinema} />
        </div>

        <div class="cinema-candidates stack">
          <section class="cinema-section-block stack">
            <div class="section-head">
              <div>
                <h2>候选分享 <span class="quiet">{sources.length || ''}</span></h2>
                <p class="quiet cinema-source-explainer">搜索只确认分享存在；包内检查才会显示是否找到当前作品和季集的文件。</p>
              </div>
              {sources.length > 0 && canDeepSearch &&
                <button type="button" class="button-secondary" disabled={blocked || unavailable}
                  onClick={() => void findSources(true)}>深度查源</button>}
              {deepSearched && <span class="chip">已深度查源</span>}
              {sourceLookup === 'partial' && <span class="chip partial">部分搜索源未完成</span>}
            </div>

            {sources.length > 0 && (batchInspectAvailable || Object.keys(inspections).length > 0) &&
              <div class="cinema-inspect-bar list-filter-bar">
                <p class="quiet" role="status">
                  已预检 {inspectedRows.length}/{candidateRows.length} · 有匹配 {matchedCount}
                  {' · '}4K 文件 {inventoryCount('4k')} · 1080P 文件 {inventoryCount('1080p')} · 失效/无匹配 {unavailableCount}
                </p>
                <div class="row-actions">
                  {batchInspectAvailable && (uncheckedCount > 0 || batchBusy) &&
                    <button type="button" class="button-secondary" disabled={batchBusy} aria-busy={batchBusy}
                      onClick={inspectMoreSources}>{batchBusy ? '正在预检…' : '继续预检 5 条'}</button>}
                  <button type="button" class="button-ghost" aria-pressed={onlyMatched}
                    onClick={() => setOnlyMatched(!onlyMatched)}>仅看有匹配</button>
                  <button type="button" class="button-ghost" onClick={sortSourcesByQuality}>按画质排序</button>
                </div>
              </div>}

            <div id="cinemaSources">
              {sources.length > 0
                ? renderSourcesTable(onlyMatched ? sources.filter(row => row.reuse_saved || stateOf(row) === 'matched') : sources,
                  false, 'cinemaSourcesTable')
                : <div id="cinemaSourcesEmptyState" class="cinema-source-empty" role="status" aria-live="polite">
                  <strong>{sourceLookup === 'searching' ? '正在查找候选分享…'
                    : sourceLookup === 'empty' ? '暂未找到候选片源'
                      : sourceLookup === 'error' ? '搜索未完成'
                        : '还没有查找候选分享'}</strong>
                  <p>{sourceLookup === 'searching' ? '搜索中，尚未开始点播。'
                    : sourceLookup === 'empty' ? '当前搜索范围没有返回分享链接。可重试搜索，或检查搜索节点状态。找到分享也不代表其中包含当前集文件。'
                      : sourceLookup === 'error' ? '查看上方错误说明，修复搜索问题后重试。'
                        : '先选择作品、季集和版本，再查找片源。找到分享仍不代表其中包含可点播文件。'}</p>
                  {canDeepSearch && <button type="button" class="button-secondary" disabled={blocked || unavailable}
                    onClick={() => void findSources(true)}>深度查源</button>}
                </div>}
            </div>
          </section>

          {filesDialogOpen && sourceInspection && <BusinessDialog id="cinemaFiles" titleId="cinemaFilesTitle"
            returnFocus={dialogOrigin.current} title="分享内文件检查" closeId="cinemaFilesClose"
            onClose={() => setFilesDialogOpen(false)}>
            <div class="section-head">
              <div><p class="quiet cinema-source-explainer">{sourceInspection.source.name}</p></div>
              <span class={'chip ' + (sourceInspection.state === 'matched' ? 'found'
                : cannotPlay(sourceInspection.state) ? 'no_source'
                  : sourceInspection.state === 'error' ? 'error' : 'searching')}>
                {sourceInspection.state === 'matched' ? `找到 ${sourceInspection.matchCount} 个文件`
                  : sourceInspection.state === 'missing' ? '未找到当前集文件'
                    : inspectionLabels[sourceInspection.state]}
              </span>
            </div>
            {sourceInspection.summary?.ai_identity && <p class="cinema-ai-identity" role="status">
              <span class="chip found">{sourceInspection.summary.ai_identity.mode === 'auto' ? 'AI 自动识别' : 'AI 建议核对'}</span>
              <span class="muted">目录：{sourceInspection.summary.ai_identity.matched_dir || '根目录'} · {
                sourceInspection.summary.ai_identity.reason || sourceInspection.summary.ai_identity.anti_censor_note || '反审核命名已纳入判断'
              }</span>
            </p>}
            {scopeWork.media_type === 'tv' && !sourceInspection.source.reuse_saved && !cannotPlay(sourceInspection.state) &&
              <div class="toolbar cinema-season-actions">
                <button type="button" class="button-secondary" disabled={blocked || sourceBusy}
                  aria-busy={activity?.kind === 'populate'}
                  onClick={() => void populateSeason(sourceInspection.source, version)}>
                  {activity?.kind === 'populate' ? '正在入库本季…' : '仅入库本季占位'}
                </button>
              </div>}
            {sourceInspection.state === 'checking' && <p class="loading-state" role="status">
              正在打开分享并核对当前作品、季集和版本…
            </p>}
            {sourceInspection.state === 'matched' && <p class="cinema-inspection-result" role="status">
              分享内找到符合当前作品范围的文件候选。点播提交时，服务端仍会再次核验。
            </p>}
            {sourceInspection.state === 'missing' && <p class="cinema-inspection-result warning" role="status">
              分享目录已读取，但没有找到符合当前作品和季集的文件。这条分享不能点播当前选择。
            </p>}
            {sourceInspection.state === 'needs_resolution' && <p class="cinema-inspection-result warning" role="status">
              已找到视频，但命名还不足以确认作品身份。可核对目录和分集后保存确认。
            </p>}
            {sourceInspection.state === 'incomplete' && <p class="cinema-inspection-result warning" role="status">
              目录尚未完整读取。仅展示已检查的文件，保存前会重新核验。
            </p>}
            {sourceInspection.state === 'conflict' && <p class="cinema-inspection-result warning" role="status">
              文件的作品、年份、季集或版本存在明确冲突，请查看文件树中的原因或检查其他分享。
            </p>}
            {Boolean(sourceInspection.identity_options?.length) && <SourceIdentityPanel
              key={sourceInspection.source.token} sourceToken={sourceInspection.source.token}
              options={sourceInspection.identity_options!} disabled={blocked || sourceBusy}
              onRefresh={() => void expand(sourceInspection.source, version)} />}
            {['dead', 'zip_only', 'empty_media'].includes(sourceInspection.state) &&
              <p class="cinema-inspection-result warning" role="status">
                {inspectionLabels[sourceInspection.state]}，不能点播当前选择。可关闭弹窗，检查其他候选分享。
              </p>}
            {sourceInspection.state === 'error' && <div class="cinema-inspection-result" role="status">
              {sourceInspection.error || sourceNotice.text || '检查没有完成。可重试包内检查；状态不明时不会把分享标记为可点播。'}
            </div>}
            {sourceInspection.state === 'error' && <button type="button" class="button-secondary"
              disabled={blocked || sourceBusy} onClick={() => void expand(sourceInspection.source, version)}>
              重新检查包内文件
            </button>}
            {sourceInspection.summary && !['checking', 'error'].includes(sourceInspection.state) &&
              <ShareProfileSummary summary={sourceInspection.summary} television={work?.media_type === 'tv'} />}
            {Boolean(sourceInspection.tree?.length) && <div class="cinema-files-tabs dialog-filter-bar"
              role="tablist" aria-label="分享文件视图"
              onKeyDown={event => {
                if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
                event.preventDefault();
                const next = event.key === 'Home' ? 'matches' : event.key === 'End' ? 'tree'
                  : filesTab === 'matches' ? 'tree' : 'matches';
                setFilesTab(next);
                document.getElementById(`cinemaFilesTab-${next}`)?.focus();
              }}>
              {(['matches', 'tree'] as const).map(tab => <button key={tab} id={`cinemaFilesTab-${tab}`} role="tab" type="button"
                aria-selected={filesTab === tab} tabIndex={filesTab === tab ? 0 : -1}
                aria-controls={tab === 'matches' ? 'cinemaFileList' : 'cinemaTreePanel'}
                onClick={() => setFilesTab(tab)}>
                {tab === 'matches' ? `当前集匹配（${sourceInspection.matchCount}）` : `全部文件树（${treeCount}）`}
              </button>)}
            </div>}
            {files !== null && <div id="cinemaFileList" hidden={filesTab !== 'matches'}
              role={sourceInspection.tree?.length ? 'tabpanel' : undefined}
              aria-labelledby={sourceInspection.tree?.length ? 'cinemaFilesTab-matches' : undefined}>
              {renderSourcesTable(files, true, 'cinemaFilesTable')}
            </div>}
            {Boolean(sourceInspection.tree?.length) && <div id="cinemaTreePanel" role="tabpanel"
              aria-labelledby="cinemaFilesTab-tree" hidden={filesTab !== 'tree'}>
              <ShareFileTree tree={sourceInspection.tree!} />
            </div>}
          </BusinessDialog>}

          {replacement && <BusinessDialog id="cinemaReplacement" titleId="cinemaReplacementHeading"
            returnFocus={dialogOrigin.current} title="确认换源" closeId="cinemaReplacementClose"
            onClose={() => setReplacement(null)}>
            <p id="cinemaReplacementTitle">{replacement.name}</p>
            <label class="field">换源原因<select id="cinemaReason" value={reason}
              onChange={event => setReason(event.currentTarget.value)}>
              {[['corrupted', '原片源无法播放'], ['wrong_episode', '季集不符'], ['dv_color_issue', '杜比视界颜色异常'],
                ['wrong_audio', '音轨不符'], ['hardcoded_ad', '内嵌广告']].map(
                ([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select></label>
            {scopeWork.media_type === 'tv' && <label class="checkbox-field cinema-apply-season">
              <input id="cinemaApplySeason" type="checkbox" checked={applySeason} disabled={actionBusy}
                onChange={event => setApplySeason(event.currentTarget.checked)} />
              <span>同步锁定本季其余未转存集并补齐占位（保持同源同画质）</span>
            </label>}
            <div class="dialog-actions">
              <button id="cinemaCancelReplace" type="button" class="button-secondary" disabled={actionBusy}
                onClick={() => setReplacement(null)}>取消</button>
              <button id="cinemaReplace" type="button" class="button button-danger" disabled={blocked}
                onClick={() => void start(replacement, version, true)}>确认换用此源</button>
            </div>
          </BusinessDialog>}
        </div>
      </div>
    </section>

    {rawFilesDialogOpen && rawInspection && <BusinessDialog id="cinemaRawFiles" titleId="cinemaRawFilesTitle"
      returnFocus={rawDialogOrigin.current} title="网盘分享包内检查" closeId="cinemaRawFilesClose"
      onClose={() => setRawFilesDialogOpen(false)}>
      <p class="cinema-source-explainer">{rawInspection.name}</p>
      <p role="status">{inspectionLabels[rawInspection.state]}</p>
      {rawInspection.state === 'checking' && <p class="quiet">正在只读检查分享目录，不会转存文件…</p>}
      {rawInspection.state === 'error' && <>
        <p class="warning">{rawInspection.error || '检查没有完成，请稍后重试。'}</p>
        <button type="button" class="button-secondary" onClick={() => void inspectRaw(rawInspection)}>重新检查包内文件</button>
      </>}
      {rawInspection.summary && !['checking', 'error'].includes(rawInspection.state) &&
        <ShareProfileSummary summary={rawInspection.summary} />}
      {Boolean(rawInspection.tree?.length) && <ShareFileTree tree={rawInspection.tree!} />}
    </BusinessDialog>}
  </div>;
}
