import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { BASE } from '../../core/base';
import { usePageScope, type Requester } from '../../core/hooks';
import { backgroundJob, session } from '../../state/session';
import { cinemaVisit, type CinemaSearchResults } from '../../state/cinemaHistory';
import { notify } from '../../state/feedback';
import { confirmDialog } from '../../state/dialog';
import { errorMessage, isAbort, type NoticeState } from '../settings/pageSupport';
import { getQualityBadge, qualityTiers } from './quality';
import type {
  Activity, BatchInspectResultItem, CandidateInspection, Catalogue, CinemaItem, Discovery, Envelope, Episode, InspectionState, IdentityOption,
  Job, JobData, LibraryPage, QualityHint, RawInspection, RawPanItem, RawPanResponse, RetainedTask, SearchMeta, ShareSummary,
  Source, SourcesResponse, SourceInspection, SourceLookupState, TreeDirGroup, Work, FollowScope,
} from './types';

export const terminal = (job: Job | null) => Boolean(job?.data && ['ready', 'preserved', 'failed'].includes(job.data.state));

function taskForReturn(task: RetainedTask | null): RetainedTask | null {
  if (!task?.job.data) return task;
  // Playback links can expire while the user is on a management page.
  const { state, message } = task.job.data;
  return { ...task, job: { ...task.job, data: { state, message } } };
}

export function safeCinemaPlayUrl(value: string,
  base = BASE): string | null {
  try {
    const url = new URL(value,
      location.href),
    prefix = base.replace(/\/$/,
      '');
    if (!['http:',
        'https:'].includes(url.protocol) || url.origin !== location.origin || url.username || url.password) return null;
    if (url.pathname !== '/play' && url.pathname !== `${prefix}/play`) return null;
    return `${prefix}/play${url.search}`;
  }
  catch {
    return null;
  }
}

function useLocalLibrary(request: Requester) {
  const visit = cinemaVisit.value;
  const { localFilter, categoryFilter, sortBy, savedOnly } = visit.filters.value;
  const query = visit.section === 'library' ? new URLSearchParams({
    q: localFilter.trim(), category: categoryFilter, saved_only: savedOnly ? '1' : '0', sort: sortBy,
  }).toString() : '';
  const [page, setPage] = useState<LibraryPage | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef<AbortController | null>(null);

  async function load(append = false) {
    if (!query || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    const previous = append && page ? page.items : [];
    setBusy(true);
    setError('');
    try {
      const data = await request<LibraryPage>(
        `/api/admin/cinema/library?${query}&offset=${previous.length}&limit=60`,
        { sequenceKey: 'cinema:library', signal: controller.signal },
      );
      if (controller.signal.aborted) return;
      if (!Array.isArray(data.items) || data.offset !== previous.length) throw new Error('片库分页异常，请刷新。');
      setPage({ ...data, items: [...previous, ...data.items] });
    } catch (reason) {
      if (!controller.signal.aborted && !isAbort(reason)) setError(errorMessage(reason));
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        setBusy(false);
      }
    }
  }

  useLayoutEffect(() => {
    setPage(null);
    setError('');
    setBusy(Boolean(query));
    if (!query) return;
    const timer = window.setTimeout(() => void load(), localFilter.trim() ? 200 : 0);
    return () => {
      window.clearTimeout(timer);
      pending.current?.abort();
      pending.current = null;
    };
  }, [query]);

  return { page, busy, error, refresh: () => load(), more: () => load(true) };
}

export function useCinema() {
  const { request } = usePageScope();
  const library = useLocalLibrary(request);
  const initial = backgroundJob.peek();
  const [discovery, setDiscovery] = useState<Discovery | null>(null);
  const [libraryTab, setLibraryTab] = useState<'saved' | 'watching' | 'trending'>('saved');
  const [searchResults, setSearchResults] = useState<CinemaItem[] | null>(null);
  const [searchMeta, setSearchMeta] = useState<SearchMeta | null>(null);
  const [rawPan, setRawPan] = useState<RawPanResponse | null>(null);
  const [keyword, setKeyword] = useState('');
  const [work, setWork] = useState<Work | null>(initial?.work || null);
  const [catalogue, setCatalogue] = useState<Catalogue | null>(initial?.catalogue || null);
  const [follow, setFollow] = useState<FollowScope>(initial?.catalogue.programme?.follow || 'main');
  const [selectedItem, setSelectedItem] = useState<CinemaItem | null>(initial?.catalogue.item || null);
  const [variant, setVariant] = useState(initial?.work.variant || '');
  const [canDeepSearch, setCanDeepSearch] = useState(false);
  const [deepSearched, setDeepSearched] = useState(false);
  const [sources, setSources] = useState<Source[]>([]);
  const [sourceLookup, setSourceLookup] = useState<SourceLookupState>('idle');
  const [inspections, setInspections] = useState<Record<string, CandidateInspection>>({});
  const inspectionRef = useRef(inspections);
  const inspectionVersions = useRef<Record<string, number>>({});
  const [activeInspectionToken, setActiveInspectionToken] = useState<string | null>(null);
  const activeSource = sources.find(row => row.token === activeInspectionToken);
  const sourceInspection: SourceInspection | null = activeSource && inspections[activeSource.token]
    ? { ...inspections[activeSource.token], source: activeSource } : null;
  const files = sourceInspection?.files ?? null;
  const [batchInspectAvailable, setBatchInspectAvailable] = useState(false);
  const [batchBusy, setBatchBusy] = useState(false);
  const [onlyMatched, setOnlyMatched] = useState(false);
  const batchController = useRef<AbortController | null>(null);
  const [rawInspection, setRawInspection] = useState<RawInspection | null>(null);
  const [rawFilesDialogOpen, setRawFilesDialogOpen] = useState(false);
  const rawController = useRef<AbortController | null>(null);
  const [filesDialogOpen, setFilesDialogOpen] = useState(false);
  const searchController = useRef<AbortController | null>(null);
  const [replacement, updateReplacement] = useState<Source | null>(null);
  const [applySeason, setApplySeason] = useState(true);
  const [reason, setReason] = useState('corrupted');
  const [job, setJob] = useState<Job | null>(initial?.job || null);
  const [parked, setParked] = useState<RetainedTask | null>(null);
  const [dockHidden, setDockHidden] = useState(false);
  const [playerUrl, setPlayerUrl] = useState<string | null>(null);
  const [searching, setSearching] = useState(false);
  const [discoveryBusy, setDiscoveryBusy] = useState(false);
  const loading = searching || discoveryBusy;
  const discoveryGeneration = useRef(0);
  const [catalogueBusy, setCatalogueBusy] = useState(false);
  const catalogueMutation = useRef(0);
  const [activity, setActivity] = useState<Activity | null>(null);
  const operation = useRef<Activity | null>(null);
  const operationId = useRef(0);
  const lastScrolledJobId = useRef<string | null>(initial?.job?.id ?? null);
  const [playerNotice, setPlayerNotice] = useState<NoticeState>({ text: '' });
  const [searchNotice, setSearchNotice] = useState<NoticeState>({ text: '' });
  const sourceBusy = activity?.phase === 'searching' || activity?.phase === 'expanding';
  const actionBusy = activity !== null;
  const [notice, setNotice] = useState<NoticeState>({
      text: '正在读取片库…'
    });
  const [sourceNotice, setSourceNotice] = useState<NoticeState>({
      text: ''
    });
  const generation = useRef(0),
  listGeneration = useRef(0),
  player = useRef<HTMLVideoElement>(null),
  epoch = useRef(session.epoch);
  const current = useRef({ work, catalogue, job, parked, dockHidden });
  current.current = { work, catalogue, job, parked, dockHidden };
  function commitCatalogue(next: Catalogue | null) {
    catalogueMutation.current++;
    current.current.catalogue = next;
    setCatalogue(next);
  }
  async function cinemaRequest<T>(path: string,
    body?: unknown,
    key = path,
    signal?: AbortSignal): Promise<T & Envelope> {
    const data = await request<T & Envelope>('/api/admin/cinema/' + path,
      {
        ...(body === undefined ? {
          }
          : {
            method: 'POST',
            body: JSON.stringify(body)
          }),
        sequenceKey: `cinema:${key}`,
        signal
      });
    if (data.code === 1) throw new Error(data.msg || '影院操作未完成，请重试。');
    return data;
  }
  function stopPlayer() {
    const video = player.current;
    if (video) {
      video.pause();
      video.removeAttribute('src');
      video.load();
    }
    setPlayerUrl(null);
    setPlayerNotice({ text: '' });
  }
  function setReplacement(row: Source | null) {
    setApplySeason(true);
    updateReplacement(row);
  }
  function detachTask() {
    stopPlayer();
    const snapshot = current.current;
    if (snapshot.job && snapshot.work && snapshot.catalogue && !terminal(snapshot.job)) setParked({
        work: snapshot.work,
        catalogue: snapshot.catalogue,
        job: snapshot.job
      });
    current.current.job = null;
    setJob(null);
    if (snapshot.parked && terminal(snapshot.parked.job)) setParked(null);
  }
  function clearSources() {
    generation.current++;
    resetInspections();
    setSources([]);
    setCanDeepSearch(false);
    setDeepSearched(false);
    setFilesDialogOpen(false);
    setSourceLookup('idle');
    setReplacement(null);
    setSourceNotice({
        text: ''
      });
    operation.current = null;
    setActivity(null);
  }
  function updateInspections(update: (previous: Record<string, CandidateInspection>) => Record<string, CandidateInspection>) {
    inspectionRef.current = update(inspectionRef.current);
    setInspections(inspectionRef.current);
  }
  function resetInspections() {
    batchController.current?.abort();
    batchController.current = null;
    inspectionVersions.current = {};
    updateInspections(() => ({}));
    setActiveInspectionToken(null);
    setBatchBusy(false);
    setOnlyMatched(false);
    setBatchInspectAvailable(false);
  }
  function clearRawInspection() {
    rawController.current?.abort();
    rawController.current = null;
    setRawInspection(null);
    setRawFilesDialogOpen(false);
  }
  function cancelSearch() {
    if (!searchController.current) return;
    searchController.current.abort();
    searchController.current = null;
    setSearching(false);
    setSearchNotice({ text: '' });
  }
  function clearSearchFeedback() {
    setSearchNotice({ text: '' });
    setSearchResults(null);
    setSearchMeta(null);
    setRawPan(null);
  }
  function resetSearch() {
    cancelSearch();
    clearRawInspection();
    clearSearchFeedback();
  }
  function editKeyword(value: string) {
    setKeyword(value);
    resetSearch();
  }
  function restoreSearch(results: CinemaSearchResults) {
    resetSearch();
    setKeyword(results.keyword);
    setSearchResults(results.items);
    setSearchMeta(results.meta);
    setSearchNotice({ text: results.message });
  }
  function browse() {
    cancelSearch();
    listGeneration.current++;
    setSearching(false);
    detachTask();
    clearSources();
    clearRawInspection();
    setWork(null);
    commitCatalogue(null);
    setSelectedItem(null);
    setCatalogueBusy(false);
    setNotice({ text: '选择作品，或输入片名开始查找。' });
    if (!discovery && !loading) void loadDiscovery(true);
  }
  async function loadDiscovery(initialLoad = false) {
    if (!initialLoad) resetSearch();
    const list = ++discoveryGeneration.current;
    const silent = initialLoad && Boolean(discovery);
    setDiscoveryBusy(!silent);
    try {
      const data = await cinemaRequest<Discovery>('discovery',
        undefined,
        'discovery');
      if (list !== discoveryGeneration.current) return;
      setDiscovery(data);
      setLibraryTab(data.saved?.length ? 'saved' : data.watching?.length ? 'watching' : data.trending?.length ? 'trending' : 'saved');
      if (!silent && !current.current.work) setNotice({
          text: '选择作品，或输入片名开始查找。'
        });
    }
    catch (error) {
      if (!isAbort(error) && list === discoveryGeneration.current) setNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      if (list === discoveryGeneration.current) setDiscoveryBusy(false);
    }
  }
  async function runCinemaSearch(smart = false) {
    const trimmed = keyword.trim();
    if (!trimmed) return;
    resetSearch();
    const controller = new AbortController();
    searchController.current = controller;
    const list = ++listGeneration.current;
    setSearching(true);
    setSearchNotice({
        text: smart ? '正在通过 AI 与相近读音扩展查找作品…' : '正在查找作品…'
      });
    try {
      const data = await cinemaRequest<{
        data: CinemaItem[];
        meta?: SearchMeta
      }
      >('search?kw=' + encodeURIComponent(trimmed) + (smart ? '&smart=1' : ''),
        undefined,
        'list', controller.signal);
      if (controller.signal.aborted || list !== listGeneration.current) return;
      const items = data.data || [];
      const meta = data.meta || null;
      setSearchResults(items);
      setSearchMeta(meta);
      if (meta?.corrected_query) {
        const modeText = meta.correction_source === 'ai' ? 'AI 智能纠错' : '拼音相近匹配';
        const reason = meta.reason ? `（${meta.reason}）` : '';
        setSearchNotice({
            text: `${modeText}：已按「${meta.corrected_query}」找到 ${items.length} 个片目${reason}。`,
            tone: 'info'
          });
      } else {
        setSearchNotice({
            text: items.length ? '' : '未在 TMDB 找到该片名，可点击“AI 扩搜”或“直搜网盘”。'
          });
      }
    }
    catch (error) {
      if (!isAbort(error) && !controller.signal.aborted && list === listGeneration.current) setSearchNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      if (searchController.current === controller) searchController.current = null;
      if (!controller.signal.aborted && list === listGeneration.current) setSearching(false);
    }
  }
  async function search(event: Event) {
    event.preventDefault();
    await runCinemaSearch(false);
  }
  async function rawSearch() {
    const trimmed = keyword.trim();
    if (!trimmed) return;
    resetSearch();
    const controller = new AbortController();
    searchController.current = controller;
    const list = ++listGeneration.current;
    setSearching(true);
    setSearchNotice({
        text: '正在直搜夸克网盘资源（跳过 TMDB 匹配）…'
      });
    try {
      const data = await cinemaRequest<RawPanResponse>('raw-search?kw=' + encodeURIComponent(trimmed),
        undefined,
        'list', controller.signal);
      if (controller.signal.aborted || list !== listGeneration.current) return;
      setRawPan(data);
      const corrected = data.corrected_query ? `（已按「${data.corrected_query}」检索）` : '';
      setSearchNotice({
          text: `网盘直搜返回 ${data.items?.length || 0} 条资源${corrected}${data.partial ? '，部分节点未完成' : ''}。`,
          tone: data.partial ? 'warning' : 'info'
        });
    }
    catch (error) {
      if (!isAbort(error) && !controller.signal.aborted && list === listGeneration.current) setSearchNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      if (searchController.current === controller) searchController.current = null;
      if (!controller.signal.aborted && list === listGeneration.current) setSearching(false);
    }
  }
  async function loadCatalogue(next: Work,
    item?: CinemaItem, refreshProgramme = false) {
    // A second event can arrive before the disabled controls have rendered.
    if (operation.current) return;
    const prevWork = current.current.work;
    const prevVariant = variant;
    const prevCatalogue = current.current.catalogue;
    const sameWork = Boolean(prevWork && prevCatalogue && prevWork.id === next.id
      && prevWork.media_type === next.media_type && prevCatalogue.item.id === next.id);
    detachTask();
    clearSources();
    const version = generation.current;
    commitCatalogue(sameWork ? prevCatalogue : null);
    setVariant(next.variant);
    setWork({ ...next, episode: 0 });
    if (item && !sameWork) setSelectedItem(item);
    setCatalogueBusy(true);
    try {
      const data = await cinemaRequest<Catalogue>('catalogue',
        {
          ...next,
          ...(refreshProgramme ? { refresh_variety: true } : {}),
          episode: 0
        },
        'catalogue');
      if (version !== generation.current) return;
      const main = data.programme ? data.episodes.filter(ep => ep.aired && ep.kind === 'main') : [];
      const requested = next.episode ?? 0;
      const keep = requested > 0 ? data.episodes.find(ep => ep.aired && ep.number === requested) : undefined;
      const episode = keep?.number ?? main.at(-1)?.number ?? data.episodes.find(ep => ep.aired)?.number ?? 0;
      commitCatalogue(data);
      setSelectedItem(data.item);
      if (!refreshProgramme) setFollow(data.programme?.follow || 'main');
      setWork({
          ...next,
          season: data.season,
          episode
        });
      if (requested > 0 && !keep) {
        setSourceNotice({
          text: `当前版本暂无第 ${requested} 集，` + (episode ? `已切换到第 ${episode} 集` : '暂无可播集'),
          tone: 'warning',
        });
      }
      setNotice({
          text: data.programme ? '已选定节目，选择期数和分段后即可点播。' : '已选定作品。确认季集后，点击智能择源并点播。'
        });
    }
    catch (error) {
      if (isAbort(error) || version !== generation.current) return;
      if (sameWork && prevWork) {
        setVariant(prevVariant);
        setWork(prevWork);
        current.current.work = prevWork;
      }
      setNotice({ text: errorMessage(error), tone: 'error' });
    }
    finally {
      if (version === generation.current) setCatalogueBusy(false);
    }
  }
  async function refreshCatalogueSilent(targetWork: Work, retried = false) {
    const version = generation.current;
    const mutation = catalogueMutation.current;
    try {
      const data = await cinemaRequest<Catalogue>('catalogue', { ...targetWork, episode: 0 }, 'catalogue-refresh');
      const activeWork = current.current.work;
      if (version !== generation.current || !activeWork || activeWork.id !== targetWork.id
        || activeWork.media_type !== targetWork.media_type || activeWork.season !== targetWork.season
        || activeWork.variant !== targetWork.variant) return;
      if (mutation !== catalogueMutation.current) {
        if (!retried) void refreshCatalogueSilent(targetWork, true);
        return;
      }
      commitCatalogue(data);
    } catch {
      // Catalogue status is supplementary; a refresh failure cannot change playback.
    }
  }
  function choose(item: CinemaItem & Partial<Work>) {
    cancelSearch();
    clearRawInspection();
    listGeneration.current++;
    setSearching(false);
    void loadCatalogue({
        id: item.id,
        media_type: item.media_type,
        ...(item.season !== undefined ? { season: item.season } : {}),
        episode: item.episode,
        variant: item.variant ?? variant
      },
      item);
  }
  function chooseEpisode(episode: Episode) {
    if (operation.current || !episode.aired) return;
    detachTask();
    clearSources();
    setWork(previous => previous ? {
        ...previous,
        episode: episode.number
      }
      : previous);
  }
  function begin(kind: Activity['kind'], phase: Activity['phase']): Activity | null {
    if (!work || !catalogue || catalogueBusy || operation.current || (current.current.job && !terminal(current.current.job))) return null;
    if (work.media_type === 'tv' && !work.episode && kind !== 'subscribe' && kind !== 'unsubscribe') return null;
    const next: Activity = { id: ++operationId.current, scope: generation.current, kind, phase, startedAt: Date.now() };
    operation.current = next;
    setActivity(next);
    return next;
  }
  function owns(active: Activity): boolean {
    return generation.current === active.scope && operation.current?.id === active.id;
  }
  function advance(active: Activity, phase: Activity['phase'], sourceName?: string) {
    if (!owns(active)) return;
    const next = { ...active, phase, sourceName };
    operation.current = next;
    setActivity(next);
  }
  function finish(active: Activity) {
    if (!owns(active)) return;
    operation.current = null;
    setActivity(null);
  }
  function operationError(error: unknown, active: Activity) {
    if (isAbort(error) || !owns(active)) return;
    if (active.phase === 'searching') setSourceLookup('error');
    setSourceNotice({ text: errorMessage(error), tone: 'error' });
    notify(errorMessage(error), 'error');
  }
  function withInspection(row: Source): Source {
    const checked = inspectionRef.current[row.token];
    return checked ? {
      ...row,
      inspection_state: checked.state,
      match_count: checked.matchCount,
      summary: checked.summary || row.summary,
    } : row;
  }
  function isSmartReady(row: Source): boolean {
    const resolved = withInspection(row);
    return Boolean(
      resolved.reuse_saved
      || (resolved.inspection_state === 'matched'
          && resolved.summary?.can_auto_select !== false
          && !resolved.summary?.truncated
          && (resolved.match_count ?? resolved.summary?.match_count ?? 0) > 0),
    );
  }
  async function requestSources(
    active: Activity,
    waitForBatch = false,
    deep = false,
  ): Promise<{ rows: Source[]; batchInspectionAvailable: boolean; canDeepSearch?: boolean; savedUnconfirmed?: boolean }> {
    setFilesDialogOpen(false);
    setSourceLookup('searching');
    resetInspections();
    setSources([]);
    setCanDeepSearch(false);
    setDeepSearched(false);
    setSourceNotice({ text: '' });
    const data = await cinemaRequest<SourcesResponse>('sources', {
      ...work,
      ...(deep ? { deep: true } : waitForBatch ? { prefer_saved: true } : {}),
    }, 'sources');
    if (!owns(active)) return { rows: [], batchInspectionAvailable: false };
    const rows = data.candidates || [];
    const canDeepSearch = data.can_deep_search === true;
    setCanDeepSearch(canDeepSearch);
    setDeepSearched(data.deep_searched === true);
    updateInspections(() => Object.fromEntries(rows.filter(row => row.inspection_state || row.summary).map(row => [row.token, {
      state: row.inspection_state || (row.summary?.match_count ? 'matched' : 'missing'),
      matchCount: row.match_count ?? row.summary?.match_count ?? 0, summary: row.summary,
    }])));
    setSources(rows);
    setBatchInspectAvailable(Boolean(data.batch_inspect_available));
    setSourceLookup(rows.length ? data.partial ? 'partial' : 'found' : 'empty');
    setReplacement(null);
    if (data.saved_unconfirmed) {
      if (data.batch_inspect_available) void runBatchInspect(uncheckedTokens(rows), active.scope);
      setSourceNotice({
        text: rows.length
          ? '无法确认已转存文件，已重新查源。请核对候选后从「更多」选择「换用此源」。'
          : '无法确认已转存文件，重新查源也未找到候选。请稍后重试。',
        tone: 'warning',
      });
      return { rows, batchInspectionAvailable: Boolean(data.batch_inspect_available), savedUnconfirmed: true };
    }
    if (data.batch_inspect_available === true) {
      if (waitForBatch) {
        if (rows.some(isSmartReady)) {
          void runBatchInspect(uncheckedTokens(rows), active.scope);
          return { rows: rows.map(withInspection), batchInspectionAvailable: true, canDeepSearch };
        }
        for (let round = 0; round < 3; round += 1) {
          const next = uncheckedTokens(rows);
          if (!next.length) break;
          await runBatchInspect(next, active.scope);
          if (!owns(active)) return { rows: [], batchInspectionAvailable: true };
          if (rows.some(isSmartReady)) break;
        }
        return { rows: rows.map(withInspection), batchInspectionAvailable: true, canDeepSearch };
      }
      void runBatchInspect(uncheckedTokens(rows), active.scope);
    }
    return { rows, batchInspectionAvailable: data.batch_inspect_available === true, canDeepSearch };
  }
  function uncheckedTokens(rows: Source[]) {
    return rows.filter(row => !row.reuse_saved && !inspectionRef.current[row.token] && !row.inspection_state).slice(0, 5).map(row => row.token);
  }
  async function runBatchInspect(tokens: string[], version: number) {
    if (!tokens.length || version !== generation.current || batchController.current) return;
    const controller = new AbortController();
    batchController.current = controller;
    const revisions = { ...inspectionVersions.current };
    const eligible = tokens.filter(token => !inspectionRef.current[token]);
    if (!eligible.length) { batchController.current = null; return; }
    updateInspections(previous => ({ ...previous, ...Object.fromEntries(eligible.map(token => [token, { state: 'checking', matchCount: 0 }])) }));
    setBatchBusy(true);
    try {
      const data = await request<Envelope & { results: BatchInspectResultItem[] }>('/api/admin/cinema/inspect-batch', {
        method: 'POST', body: JSON.stringify({ tokens: eligible }), sequenceKey: 'cinema:inspect-batch', signal: controller.signal,
      });
      if (version !== generation.current || controller.signal.aborted) return;
      if (data.code === 1) throw new Error(data.msg || '批量检查未完成，请稍后重试。');
      const results = eligible.filter(token => (inspectionVersions.current[token] || 0) === (revisions[token] || 0)).map(token =>
        data.results?.find(row => row.token === token) || { token, state: 'error' as const, match_count: 0, error: '检查未返回结果，请单独重试。' });
      updateInspections(previous => ({ ...previous, ...Object.fromEntries(results.map(row => [row.token, {
        state: row.state, matchCount: row.match_count, summary: row.summary, error: row.error,
      }])) }));
      setSources(previous => previous.map(row => {
        const result = results.find(item => item.token === row.token);
        return result ? { ...row, quality: result.quality || row.quality, summary: result.summary || row.summary,
          inspection_state: result.state, match_count: result.match_count } : row;
      }));
    } catch (error) {
      if (version !== generation.current || controller.signal.aborted || isAbort(error)) return;
      updateInspections(previous => ({ ...previous, ...Object.fromEntries(eligible.filter(token =>
        (inspectionVersions.current[token] || 0) === (revisions[token] || 0)).map(token => [token, {
        state: 'error', matchCount: 0, error: errorMessage(error),
      }])) }));
    } finally {
      if (batchController.current === controller) {
        batchController.current = null;
        setBatchBusy(false);
      }
    }
  }
  function inspectMoreSources() {
    if (batchInspectAvailable) void runBatchInspect(uncheckedTokens(sources), generation.current);
  }
  function sortSourcesByQuality() {
    const rank = (row: Source) => {
      if (row.reuse_saved) return -1;
      const inspection = inspectionRef.current[row.token];
      const state = inspection?.state || row.inspection_state;
      if (state === 'matched') {
        const hint = row.quality || inspection?.summary?.matched_best_quality;
        const tier = hint?.tier || getQualityBadge(hint)?.text.toLowerCase();
        return Math.min(...qualityTiers.map((value, index) => value === tier ? index : 5));
      }
      if (['missing', 'dead', 'zip_only', 'empty_media'].includes(state || '')) return 7;
      return 6;
    };
    setSources(previous => previous.slice().sort((a, b) => rank(a) - rank(b)));
  }
  async function findSources(deep = false): Promise<Source[]> {
    const active = begin('sources', 'searching');
    if (!active) return [];
    try { return (await requestSources(active, false, deep)).rows; }
    catch (error) { operationError(error, active); return []; }
    finally { finish(active); }
  }
  async function submit(row: Source, active: Activity, replace: boolean) {
    if (!owns(active)) return;
    detachTask();
    advance(active, 'submitting', row.name);
    setSourceNotice({ text: '正在提交点播任务，请稍候…' });
    const data = await cinemaRequest<{ job: string }>(replace ? 'replace' : 'add', {
      token: row.token,
      ...(replace ? { reason } : {}),
      ...(replace && work?.media_type === 'tv' ? { apply_season: applySeason } : {}),
    }, 'start');
    if (!owns(active)) return;
    const next: Job = {
      id: data.job,
      title: selectedItem?.title || catalogue?.item.title || '点播任务',
      data: null,
      message: data.msg || '任务已提交，等待服务端处理。',
      sourceName: row.name,
      startedAt: Date.now(),
    };
    current.current.job = next;
    setJob(next);
    setSourceNotice({ text: '' });
    setReplacement(null);
    notify('已提交点播任务，正在处理…', 'info');
  }
  async function smartPlay() {
    const active = begin('smart', 'searching');
    if (!active) return;
    try {
      let result = await requestSources(active, true);
      if (!owns(active) || result.savedUnconfirmed) return;
      if (!result.rows.some(isSmartReady) && result.canDeepSearch) {
        result = await requestSources(active, true, true);
      }
      const rows = result.rows;
      if (!owns(active)) return;
      const ready = rows.map(withInspection).find(isSmartReady);
      const legacy = !result.batchInspectionAvailable && rows.find(row =>
        !row.inspection_state && !row.summary?.truncated && row.summary?.can_auto_select !== false);
      const selected = ready || legacy;
      if (selected && owns(active)) {
        await submit(selected, active, false);
      } else if (rows.length && owns(active)) {
        setSourceNotice({ text: '暂未确认可用片源；可检查更多候选后再点播。', tone: 'warning' });
      }
    }
    catch (error) { operationError(error, active); }
    finally { finish(active); }
  }
  async function start(row: Source, version: number, replace = false) {
    if (version !== generation.current) return;
    const active = begin(replace ? 'replace' : 'add', replace ? 'confirming' : 'submitting');
    if (!active) return;
    try {
      if (replace && !await confirmDialog({
        title: `为《${selectedItem?.title || '当前作品'}》换源？`,
        body: '将使用新片源替换当前选定季集与版本。旧片源只有在新源确认可用、保护检查通过后才会清理；未知写入结果将保留并等待核实。',
        details: [
          { label: '新片源', value: row.name },
          { label: '季集', value: work?.media_type === 'tv' ? `第 ${work.season} 季 第 ${work.episode} 集` : '电影' },
          { label: '版本', value: work?.variant || '标准版本' },
          { label: '原因', value: ({
            corrupted: '原片源无法播放', wrong_episode: '季集不符', dv_color_issue: '杜比视界颜色异常',
            wrong_audio: '音轨不符', hardcoded_ad: '内嵌广告',
          } as Record<string, string>)[reason] || reason },
        ],
        confirmText: '确认换用此片源',
        tone: 'danger',
      })) return;
      await submit(row, active, replace);
    }
    catch (error) { operationError(error, active); }
    finally { finish(active); }
  }
  async function expand(row: Source, version: number) {
    if (version !== generation.current) return;
    const active = begin('files', 'expanding');
    if (!active) return;
    inspectionVersions.current[row.token] = (inspectionVersions.current[row.token] || 0) + 1;
    try {
      setFilesDialogOpen(true);
      setActiveInspectionToken(row.token);
      updateInspections(previous => ({ ...previous, [row.token]: { state: 'checking', matchCount: 0 } }));
      setSourceNotice({ text: '' });
      setSourceNotice({ text: '正在读取分享包，核对当前季集的文件…' });
      const data = await cinemaRequest<{
        files: Source[]; state?: InspectionState; summary?: ShareSummary; tree?: TreeDirGroup[]; quality?: QualityHint;
        identity_options?: IdentityOption[];
      }>('files', { token: row.token }, 'files');
      if (!owns(active)) return;
      const matches = data.files || [];
      const state = data.state || (matches.length ? 'matched' : 'missing');
      updateInspections(previous => ({ ...previous, [row.token]: {
        state, matchCount: matches.length, files: matches, summary: data.summary, tree: data.tree,
        identity_options: data.identity_options,
      } }));
      setSources(previous => previous.map(item => item.token === row.token ? {
        ...item, summary: data.summary || item.summary, quality: data.quality || item.quality,
        inspection_state: state, match_count: matches.length,
      } : item));
      setSourceNotice({ text: '' });
    }
    catch (error) {
      if (owns(active) && !isAbort(error)) updateInspections(previous => ({ ...previous, [row.token]: {
        state: 'error', matchCount: 0, error: errorMessage(error),
      } }));
      operationError(error, active);
    }
    finally { finish(active); }
  }
  async function inspectRaw(entry: RawPanItem) {
    if (!entry.token) return;
    rawController.current?.abort();
    const controller = new AbortController();
    rawController.current = controller;
    const list = listGeneration.current;
    setRawFilesDialogOpen(true);
    const initial: RawInspection = { token: entry.token, name: entry.name, share_url: entry.share_url, state: 'checking' };
    setRawInspection(initial);
    try {
      const data = await request<Envelope & Omit<RawInspection, 'token'>>('/api/admin/cinema/raw-files', {
        method: 'POST', body: JSON.stringify({ token: entry.token }), sequenceKey: 'cinema:raw-files', signal: controller.signal,
      });
      if (controller.signal.aborted || list !== listGeneration.current) return;
      if (data.code === 1) throw new Error(data.msg || '分享检查未完成，请稍后重试。');
      setRawInspection({ ...initial, ...data });
      setRawPan(previous => previous ? { ...previous, items: previous.items.map(row => row.token === entry.token ? {
        ...row, quality: data.quality || row.quality, summary: data.summary || row.summary, inspection_state: data.state,
      } : row) } : previous);
    } catch (error) {
      if (!isAbort(error) && !controller.signal.aborted && list === listGeneration.current)
        setRawInspection({ ...initial, state: 'error', error: errorMessage(error) });
    } finally {
      if (rawController.current === controller) rawController.current = null;
    }
  }
  async function changeSubscription(subscribed: boolean) {
    if (!work || work.media_type !== 'tv' || !work.season || !catalogue
      || catalogue.item.id !== work.id || catalogue.season !== work.season) {
      setSourceNotice({ text: '无法确认当前作品和季号，请重新选择正季后再操作追更。', tone: 'error' });
      return;
    }
    const active = subscribed ? begin('subscribe', 'subscribing') : begin('unsubscribe', 'unsubscribing');
    if (!active) return;
    catalogueMutation.current++;
    try {
      setSourceNotice({ text: subscribed ? '正在提交本季追更订阅…' : '正在取消本季追更…' });
      const payload = subscribed && catalogue.programme ? { ...work, follow } : work;
      const data = await cinemaRequest<Envelope>(active.kind, payload, 'subscribe');
      void loadDiscovery(true);
      const previous = current.current.catalogue;
      if (!owns(active) || !previous) return;
      commitCatalogue({
        ...previous, subscribed,
        programme: previous.programme && { ...previous.programme, subscribed, follow },
      });
      setSourceNotice({ text: data.msg || (subscribed ? '本季已提交追更订阅。' : '已取消本季追更。'), tone: 'success' });
    }
    catch (error) { operationError(error, active); }
    finally { finish(active); }
  }
  async function populateSeason(row: Source, version: number) {
    if (version !== generation.current || work?.media_type !== 'tv') return;
    const active = begin('populate', 'populating');
    if (!active) return;
    const targetWork = work;
    try {
      const data = await cinemaRequest<{ populated_count: number }>('populate-season', { token: row.token }, 'populate');
      if (!owns(active)) return;
      const text = `已同步入库本季 ${data.populated_count} 集占位（不占网盘空间）`;
      setSourceNotice({ text, tone: 'success' });
      notify(text, 'success');
      await refreshCatalogueSilent(targetWork);
    } catch (error) { operationError(error, active); }
    finally { finish(active); }
  }
  async function poll(id: string) {
    try {
      const data = await cinemaRequest<JobData>('job?id=' + encodeURIComponent(id),
        undefined,
        `job:${id}`);
      if (current.current.job?.id !== id) return;
      const ready = data.state === 'ready' && current.current.job.data?.state !== 'ready';
      const next = {
          ...current.current.job,
          data,
          message: data.message + (data.cleanup_pending ? '；旧片源清理仍待重试。' : ''),
          pollError: undefined
        };
      current.current.job = next;
      setJob(next);
      if (ready && current.current.work) void refreshCatalogueSilent(current.current.work);
    }
    catch (error) {
      if (!isAbort(error) && current.current.job?.id === id) setJob(previous => previous?.id === id ? {
          ...previous,
          pollError: errorMessage(error) + '；任务结果尚未更新，可刷新状态。'
        }
        : previous);
    }
  }
  async function pollParked(id: string) {
    try {
      const data = await cinemaRequest<JobData>('job?id=' + encodeURIComponent(id),
        undefined,
        `job:${id}`);
      if (current.current.parked?.job.id !== id) return;
      setParked(previous => previous?.job.id === id ? {
          ...previous,
          job: {
            ...previous.job,
            data,
            message: data.message + (data.cleanup_pending ? '；旧片源清理仍待重试。' : ''),
            pollError: undefined
          }
        }
        : previous);
    }
    catch (error) {
      if (!isAbort(error) && current.current.parked?.job.id === id) setParked(previous => previous?.job.id === id ? {
          ...previous,
          job: {
            ...previous.job,
            pollError: errorMessage(error) + '；可恢复任务后刷新状态。'
          }
        }
        : previous);
    }
  }
  function restoreTask() {
    if (!parked || operation.current) return false;
    stopPlayer();
    clearSources();
    setWork(parked.work);
    commitCatalogue(parked.catalogue);
    setFollow(parked.catalogue.programme?.follow || 'main');
    setSelectedItem(parked.catalogue.item);
    setVariant(parked.work.variant);
    current.current = { ...current.current, ...parked, parked: null };
    setJob(parked.job);
    setParked(null);
    setCatalogueBusy(false);
    return true;
  }
  function preview() {
    if (!job?.data?.play_url) return;
    const url = safeCinemaPlayUrl(job.data.play_url);
    if (!url) {
      setPlayerNotice({
          text: '服务端试播地址不在同源 /play 入口，已阻止加载；请刷新任务状态或在 Jellyfin 中核实。',
          tone: 'error'
        });
      return;
    }
    setPlayerNotice({ text: '正在连接播放入口…' });
    const target = new URL(url, location.origin);
    const flags = target.searchParams.getAll('web');
    // Avoid re-encoding the original query on normal links and old receipts.
    if (!flags.length) setPlayerUrl(url + (url.includes('?') ? '&' : '?') + 'web=1');
    else if (flags.length === 1 && flags[0] === '1') setPlayerUrl(url);
    else {
      target.searchParams.set('web', '1');
      setPlayerUrl(target.pathname + target.search);
    }
  }
  async function copyShare(href: string) {
    try {
      if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(href);
      else {
        const origin = document.activeElement;
        const textarea = document.createElement('textarea');
        textarea.className = 'sr-only';
        textarea.value = href;
        textarea.readOnly = true;
        // A fallback inside the active dialog remains focusable in the top layer.
        (document.querySelector('dialog[open] .dialog-content') || document.body).append(textarea);
        try {
          textarea.select();
          textarea.setSelectionRange(0, href.length);
          if (!document.execCommand?.('copy')) throw new Error('复制失败，请长按分享链接复制或使用 HTTPS 后重试。');
        }
        finally {
          textarea.remove();
          if (origin instanceof HTMLElement && origin.isConnected) origin.focus({ preventScroll: true });
        }
      }
      if (session.epoch === epoch.current) {
        setNotice({ text: '已复制分享链接。', tone: 'success' });
        notify('已复制分享链接。', 'success');
      }
    }
    catch (error) {
      if (session.epoch === epoch.current) {
        setNotice({ text: errorMessage(error), tone: 'error' });
        notify(errorMessage(error), 'error');
      }
    }
  }
  useEffect(() => {
    if (!job || replacement || filesDialogOpen || job.id === lastScrolledJobId.current) return;
    lastScrolledJobId.current = job.id;
    const element = document.getElementById('cinemaPlaybackStatus');
    if (!element) return;
    const rect = element.getBoundingClientRect();
    if (rect.top < 64 || rect.bottom > window.innerHeight) element.scrollIntoView?.({
      block: 'start', behavior: window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth',
    });
  }, [job?.id, replacement, filesDialogOpen]);
  useEffect(() => {
      backgroundJob.value = null;
      void loadDiscovery(true);
      return () => {
        generation.current++;
        discoveryGeneration.current++;
        listGeneration.current++;
        searchController.current?.abort();
        batchController.current?.abort();
        rawController.current?.abort();
        const video = player.current;
        if (video) {
          video.pause();
          video.removeAttribute('src');
          video.load();
        }
        if (session.epoch !== epoch.current) return;
        // Keep the task data, never the previous page's player or callbacks.
        const { job, work, catalogue, parked, dockHidden } = current.current;
        backgroundJob.value = taskForReturn(job && work && catalogue && (!terminal(job) || !dockHidden)
          ? { job, work, catalogue }
          : parked);
      };
    },
    []);
  useEffect(() => {
      if (!job) return;
      if (terminal(job)) {
        // Refresh a completed task once on re-entry. A normal poll finishing
        // on the current page does not change job.id or restart this effect.
        if (job.data?.state !== 'failed' && current.current.job?.id === job.id) void poll(job.id);
        return;
      }
      let timer: ReturnType<typeof setTimeout> | undefined;
      let cancelled = false;
      async function tick() {
        if (cancelled || document.hidden) return;
        await poll(job!.id);
        if (!cancelled && current.current.job?.id === job!.id && !terminal(current.current.job)) timer = setTimeout(() => void tick(),
          2000);
      }
      const visible = () => {
        if (timer) clearTimeout(timer);
        if (!document.hidden) void tick();
      };
      void tick();
      document.addEventListener('visibilitychange',
        visible);
      return () => {
        cancelled = true;
        if (timer) clearTimeout(timer);
        document.removeEventListener('visibilitychange',
          visible);
      };
    },
    [job?.id]);
  useEffect(() => {
      if (!parked || terminal(parked.job)) return;
      let timer: ReturnType<typeof setTimeout> | undefined;
      let cancelled = false;
      async function tick() {
        if (cancelled || document.hidden) return;
        await pollParked(parked!.job.id);
        if (!cancelled && current.current.parked?.job.id === parked!.job.id && !terminal(current.current.parked.job)) timer = setTimeout(() => void tick(),
          5000);
      }
      const visible = () => {
        if (timer) clearTimeout(timer);
        if (!document.hidden) void tick();
      };
      void tick();
      document.addEventListener('visibilitychange',
        visible);
      return () => {
        cancelled = true;
        if (timer) clearTimeout(timer);
        document.removeEventListener('visibilitychange',
          visible);
      };
    },
    [parked?.job.id]);
  useEffect(() => {
      if (playerUrl) void player.current?.play()?.catch(() => setPlayerNotice({
            text: '浏览器尚未开始播放，请点击播放器的播放按钮。'
          }));
    },
    [playerUrl]);
  useEffect(() => {
      const onKeyDown = (event: KeyboardEvent) => {
        if (event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey) return;
        const target = event.target as HTMLElement | null;
        if (target && (['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName) || target.isContentEditable)) return;
        if (document.querySelector('dialog[open]')) return;
        const input = document.getElementById('cinemaKeyword') as HTMLInputElement | null;
        if (!input || input.offsetParent === null) return;
        event.preventDefault();
        input.focus();
      };
      document.addEventListener('keydown', onKeyDown);
      return () => document.removeEventListener('keydown', onKeyDown);
    },
    []);
  return {
    discovery, library, libraryTab, setLibraryTab, searchResults, searchMeta, rawPan, keyword, editKeyword, resetSearch, restoreSearch, cancelSearch,
    inspections, activeInspectionToken, batchInspectAvailable, batchBusy, onlyMatched, setOnlyMatched, inspectMoreSources, sortSourcesByQuality,
    inspectRaw, rawInspection, rawFilesDialogOpen, setRawFilesDialogOpen,
    work, catalogue, selectedItem, variant, canDeepSearch, deepSearched, follow, setFollow, sources, files, sourceLookup, sourceInspection, replacement, setReplacement, filesDialogOpen, setFilesDialogOpen,
    reason, setReason, applySeason, setApplySeason, job, parked, dockHidden, setDockHidden,
    playerUrl, player, loading, catalogueBusy, sourceBusy, actionBusy,
    notice, searchNotice, sourceNotice, playerNotice, setPlayerNotice, activity, generation, browse, loadDiscovery, search, rawSearch, runCinemaSearch,
    loadCatalogue, choose, chooseEpisode, findSources, smartPlay, start, expand, populateSeason, poll, restoreTask, preview, copyShare,
    subscribe: () => changeSubscription(true), unsubscribe: () => changeSubscription(false),
  };
}
