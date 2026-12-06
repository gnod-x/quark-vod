import { useEffect, useRef, useState } from 'preact/hooks';
import { BASE } from '../../core/base';
import { usePageScope } from '../../core/hooks';
import { backgroundJob, session } from '../../state/session';
import { notify } from '../../state/feedback';
import { confirmDialog } from '../../state/dialog';
import { errorMessage, isAbort, type NoticeState } from '../settings/pageSupport';
import type { Activity, Catalogue, CinemaItem, Discovery, Envelope, Episode, Job, JobData, RawPanResponse, RetainedTask, SearchMeta, Source, SourceInspection, SourceLookupState, Work } from './types';

let retainedTask: RetainedTask | null = null;
export const terminal = (job: Job | null) => Boolean(job?.data && ['ready', 'preserved', 'failed'].includes(job.data.state));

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

export function useCinema() {
  const { request } = usePageScope();
  const initial = retainedTask && backgroundJob.value?.id === retainedTask.job.id ? retainedTask : null;
  const [discovery, setDiscovery] = useState<Discovery | null>(null);
  const [libraryTab, setLibraryTab] = useState<'saved' | 'watching' | 'trending'>('saved');
  const [searchResults, setSearchResults] = useState<CinemaItem[] | null>(null);
  const [searchMeta, setSearchMeta] = useState<SearchMeta | null>(null);
  const [rawPan, setRawPan] = useState<RawPanResponse | null>(null);
  const [keyword, setKeyword] = useState('');
  const [work, setWork] = useState<Work | null>(initial?.work || null);
  const [catalogue, setCatalogue] = useState<Catalogue | null>(initial?.catalogue || null);
  const [selectedItem, setSelectedItem] = useState<CinemaItem | null>(initial?.catalogue.item || null);
  const [variant, setVariant] = useState(initial?.work.variant || '');
  const [sources, setSources] = useState<Source[]>([]);
  const [files, setFiles] = useState<Source[] | null>(null);
  const [sourceLookup, setSourceLookup] = useState<SourceLookupState>('idle');
  const [sourceInspection, setSourceInspection] = useState<SourceInspection | null>(null);
  const [filesDialogOpen, setFilesDialogOpen] = useState(false);
  const [replacement, setReplacement] = useState<Source | null>(null);
  const [reason, setReason] = useState('corrupted');
  const [job, setJob] = useState<Job | null>(initial?.job || null);
  const [parked, setParked] = useState<RetainedTask | null>(null);
  const [playerUrl, setPlayerUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [catalogueBusy, setCatalogueBusy] = useState(false);
  const [activity, setActivity] = useState<Activity | null>(null);
  const operation = useRef<Activity | null>(null);
  const operationId = useRef(0);
  const lastScrolledJobId = useRef<string | null>(initial?.job?.id ?? null);
  const [playerNotice, setPlayerNotice] = useState<NoticeState>({ text: '' });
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
  const current = useRef({
      work,
      catalogue,
      job,
      parked
    });
  current.current = {
    work,
    catalogue,
    job,
    parked
  };
  async function cinemaRequest<T>(path: string,
    body?: unknown,
    key = path): Promise<T & Envelope> {
    const data = await request<T & Envelope>('/api/admin/cinema/' + path,
      {
        ...(body === undefined ? {
          }
          : {
            method: 'POST',
            body: JSON.stringify(body)
          }),
        sequenceKey: `cinema:${key}`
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
    setSources([]);
    setFiles(null);
    setFilesDialogOpen(false);
    setSourceLookup('idle');
    setSourceInspection(null);
    setReplacement(null);
    setSourceNotice({
        text: ''
      });
    operation.current = null;
    setActivity(null);
  }
  function browse(clearSearch = false) {
    listGeneration.current++;
    setLoading(false);
    detachTask();
    clearSources();
    setWork(null);
    setCatalogue(null);
    setSelectedItem(null);
    setCatalogueBusy(false);
    if (clearSearch) {
      setSearchResults(null);
      setSearchMeta(null);
      setRawPan(null);
      setKeyword('');
    }
    setNotice({
        text: clearSearch || (searchResults === null && rawPan === null) ? '选择作品，或输入片名开始查找。' : '搜索结果已保留，可继续选择作品。'
      });
  }
  async function loadDiscovery() {
    const list = ++listGeneration.current;
    setLoading(true);
    try {
      const data = await cinemaRequest<Discovery>('discovery',
        undefined,
        'list');
      if (list !== listGeneration.current) return;
      setDiscovery(data);
      setLibraryTab(data.saved?.length ? 'saved' : data.watching?.length ? 'watching' : data.trending?.length ? 'trending' : 'saved');
      setSearchResults(null);
      setSearchMeta(null);
      setRawPan(null);
      setNotice({
          text: '选择作品，或输入片名开始查找。'
        });
    }
    catch (error) {
      if (!isAbort(error) && list === listGeneration.current) setNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      if (list === listGeneration.current) setLoading(false);
    }
  }
  async function runCinemaSearch(smart = false) {
    const trimmed = keyword.trim();
    if (!trimmed) return;
    browse();
    setRawPan(null);
    const list = ++listGeneration.current;
    setLoading(true);
    setNotice({
        text: smart ? '正在通过 AI 与相近读音扩展查找作品…' : '正在查找作品…'
      });
    try {
      const data = await cinemaRequest<{
        data: CinemaItem[];
        meta?: SearchMeta
      }
      >('search?kw=' + encodeURIComponent(trimmed) + (smart ? '&smart=1' : ''),
        undefined,
        'list');
      if (list !== listGeneration.current) return;
      const items = data.data || [];
      const meta = data.meta || null;
      setSearchResults(items);
      setSearchMeta(meta);
      if (meta?.corrected_query) {
        const modeText = meta.correction_source === 'ai' ? 'AI 智能纠错' : '拼音相近匹配';
        const reason = meta.reason ? `（${meta.reason}）` : '';
        setNotice({
            text: `${modeText}：已按「${meta.corrected_query}」找到 ${items.length} 个片目${reason}。`,
            tone: 'info'
          });
      } else {
        setNotice({
            text: items.length ? `${items.length} 个片目。` : '未在 TMDB 找到该片名，可点击“AI 扩搜”或“直搜网盘”。'
          });
      }
    }
    catch (error) {
      if (!isAbort(error) && list === listGeneration.current) setNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      if (list === listGeneration.current) setLoading(false);
    }
  }
  async function search(event: Event) {
    event.preventDefault();
    await runCinemaSearch(false);
  }
  async function rawSearch() {
    const trimmed = keyword.trim();
    if (!trimmed) return;
    browse();
    setSearchResults(null);
    setSearchMeta(null);
    const list = ++listGeneration.current;
    setLoading(true);
    setNotice({
        text: '正在直搜夸克网盘资源（跳过 TMDB 匹配）…'
      });
    try {
      const data = await cinemaRequest<RawPanResponse>('raw-search?kw=' + encodeURIComponent(trimmed),
        undefined,
        'list');
      if (list !== listGeneration.current) return;
      setRawPan(data);
      const corrected = data.corrected_query ? `（已按「${data.corrected_query}」检索）` : '';
      setNotice({
          text: `网盘直搜返回 ${data.items?.length || 0} 条资源${corrected}${data.partial ? '，部分节点未完成' : ''}。`,
          tone: data.partial ? 'warning' : 'info'
        });
    }
    catch (error) {
      if (!isAbort(error) && list === listGeneration.current) setNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      if (list === listGeneration.current) setLoading(false);
    }
  }
  async function loadCatalogue(next: Work,
    item?: CinemaItem) {
    detachTask();
    clearSources();
    const version = generation.current;
    setWork({
        ...next,
        episode: 0
      });
    setCatalogue(previous => previous?.item.id === next.id ? previous : null);
    if (item) setSelectedItem(item);
    setCatalogueBusy(true);
    try {
      const data = await cinemaRequest<Catalogue>('catalogue',
        {
          ...next,
          episode: 0
        },
        'catalogue');
      if (version !== generation.current) return;
      setCatalogue(data);
      setSelectedItem(data.item);
      setWork({
          ...next,
          season: data.season,
          episode: data.episodes?.find(episode => episode.aired)?.number || 0
        });
      setNotice({
          text: '已选定作品。确认季集后，点击智能择源并点播。'
        });
    }
    catch (error) {
      if (!isAbort(error) && version === generation.current) setNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      if (version === generation.current) setCatalogueBusy(false);
    }
  }
  function choose(item: CinemaItem) {
    listGeneration.current++;
    setLoading(false);
    void loadCatalogue({
        id: item.id,
        media_type: item.media_type,
        variant
      },
      item);
  }
  function chooseEpisode(episode: Episode) {
    detachTask();
    clearSources();
    setWork(previous => previous ? {
        ...previous,
        episode: episode.number
      }
      : previous);
  }
  function begin(kind: Activity['kind'], phase: Activity['phase']): Activity | null {
    if (!work || catalogueBusy || operation.current || (current.current.job && !terminal(current.current.job))) return null;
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
    if (active.phase === 'expanding') setSourceInspection(previous => previous ? { ...previous, state: 'error' } : previous);
    setSourceNotice({ text: errorMessage(error), tone: 'error' });
    notify(errorMessage(error), 'error');
  }
  async function requestSources(active: Activity): Promise<Source[]> {
    setFilesDialogOpen(false);
    setSourceLookup('searching');
    setSourceInspection(null);
    setFiles(null);
    setSources([]);
    setSourceNotice({ text: '' });
    const data = await cinemaRequest<{ candidates: Source[]; partial?: boolean }>('sources', work, 'sources');
    if (!owns(active)) return [];
    const rows = data.candidates || [];
    setSources(rows);
    setSourceLookup(rows.length ? data.partial ? 'partial' : 'found' : 'empty');
    setReplacement(null);
    return rows;
  }
  async function findSources(): Promise<Source[]> {
    const active = begin('sources', 'searching');
    if (!active) return [];
    try { return await requestSources(active); }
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
      const rows = await requestSources(active);
      if (rows.length && owns(active)) await submit(rows[0], active, false);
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
    try {
      setFilesDialogOpen(true);
      setSourceInspection({ source: row, state: 'checking', matchCount: 0 });
      setFiles(null);
      setSourceNotice({ text: '' });
      setSourceNotice({ text: '正在读取分享包，核对当前季集的文件…' });
      const data = await cinemaRequest<{ files: Source[] }>('files', { token: row.token }, 'files');
      if (!owns(active)) return;
      const matches = data.files || [];
      setFiles(matches);
      setSourceInspection({ source: row, state: matches.length ? 'matched' : 'missing', matchCount: matches.length });
      setSourceNotice({ text: '' });
    }
    catch (error) { operationError(error, active); }
    finally { finish(active); }
  }
  async function subscribe() {
    const active = begin('subscribe', 'subscribing');
    if (!active) return;
    try {
      setSourceNotice({ text: '正在提交本季追更订阅…' });
      const data = await cinemaRequest<Envelope>('subscribe', work, 'subscribe');
      if (!owns(active)) return;
      setSourceNotice({ text: data.msg || '本季已提交追更订阅。', tone: 'success' });
      setDiscovery(null);
    }
    catch (error) { operationError(error, active); }
    finally { finish(active); }
  }
  async function poll(id: string) {
    try {
      const data = await cinemaRequest<JobData>('job?id=' + encodeURIComponent(id),
        undefined,
        `job:${id}`);
      if (current.current.job?.id !== id) return;
      setJob(previous => previous?.id === id ? {
          ...previous,
          data,
          message: data.message + (data.cleanup_pending ? '；旧片源清理仍待重试。' : ''),
          pollError: undefined
        }
        : previous);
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
    if (!parked) return;
    stopPlayer();
    clearSources();
    setWork(parked.work);
    setCatalogue(parked.catalogue);
    setSelectedItem(parked.catalogue.item);
    setVariant(parked.work.variant);
    current.current.job = parked.job;
    current.current.parked = null;
    setJob(parked.job);
    setParked(null);
    setCatalogueBusy(false);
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
    setPlayerUrl(url);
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
      retainedTask = null;
      void loadDiscovery();
      return () => {
        generation.current++;
        listGeneration.current++;
        const video = player.current;
        if (video) {
          video.pause();
          video.removeAttribute('src');
          video.load();
        }
        const snapshot = current.current;
        const save = snapshot.job && snapshot.work && snapshot.catalogue && !terminal(snapshot.job) ? {
          work: snapshot.work,
          catalogue: snapshot.catalogue,
          job: snapshot.job
        }
        : snapshot.parked;
        retainedTask = session.epoch === epoch.current ? save : null;
        if (save && session.epoch === epoch.current) backgroundJob.value = {
          id: save.job.id,
          title: save.job.title,
          status: save.job.data?.state || 'queued'
        };
      };
    },
    []);
  useEffect(() => {
      if (!job || terminal(job)) return;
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
    discovery, libraryTab, setLibraryTab, searchResults, searchMeta, rawPan, keyword, setKeyword,
    work, catalogue, selectedItem, variant, setVariant, sources, files, sourceLookup, sourceInspection, replacement, setReplacement, filesDialogOpen, setFilesDialogOpen,
    reason, setReason, job, parked, playerUrl, player, loading, catalogueBusy, sourceBusy, actionBusy,
    notice, sourceNotice, playerNotice, setPlayerNotice, activity, generation, browse, loadDiscovery, search, rawSearch, runCinemaSearch,
    loadCatalogue, choose, chooseEpisode, findSources, smartPlay, start, expand, subscribe, poll, restoreTask, preview, copyShare,
  };
}
