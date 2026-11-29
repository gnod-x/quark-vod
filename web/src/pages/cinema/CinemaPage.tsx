import { useEffect, useRef, useState } from 'preact/hooks';
import { BASE } from '../../core/base';
import { usePageScope } from '../../core/hooks';
import { backgroundJob, session } from '../../state/session';
import { navigate } from '../../state/router';
import { maintainWork } from '../../state/workspace';
import { confirmDialog } from '../../state/dialog';
import { ObiStrip } from '../../components/ObiStrip';
import { Icon } from '../../components/Icons';
import { ResponsiveTable } from '../../components/ResponsiveTable';
import { LocalNotice, PageHeading, errorMessage, isAbort, number, safePublicUrl, state, type NoticeState } from '../settings/pageSupport';
interface CinemaItem {
  id: number;
  media_type: 'movie' | 'tv';
  title: string;
  year?: number | string;
  overview?: string;
  poster?: string;
  next_air_date?: string
}
interface Work {
  id: number;
  media_type: 'movie' | 'tv';
  variant: string;
  season?: number;
  episode?: number
}
interface Episode {
  number: number;
  name?: string;
  aired: boolean
}
interface Catalogue {
  item: CinemaItem;
  season: number;
  seasons: Array<{
    number: number;
    name?: string
  }
  >;
  episodes: Episode[]
}
interface Discovery {
  saved: CinemaItem[];
  watching: CinemaItem[];
  trending: CinemaItem[];
  trending_error?: string
}
interface Source {
  token: string;
  name: string;
  quality?: {
    level?: string;
    label?: string
  };
  size?: number;
  reuse_saved?: boolean;
  ai_reason?: string;
  ai_verified?: boolean
}
interface SearchMeta {
  original_query?: string;
  corrected_query?: string | null;
  correction_source?: string | null;
  reason?: string;
  ai_enabled?: boolean
}
interface RawPanItem {
  name: string;
  share_url: string;
  sources?: string[];
  quality?: {
    level?: string;
    label?: string
  };
  published_at?: string
}
interface RawPanResponse {
  query: string;
  corrected_query?: string | null;
  correction_source?: string | null;
  reason?: string;
  partial?: boolean;
  total?: number;
  items: RawPanItem[]
}
interface JobData {
  state: string;
  message: string;
  cleanup_pending?: boolean;
  play_url?: string;
  jellyfin_url?: string
}
interface Job {
  id: string;
  title: string;
  data: JobData | null;
  message: string
}
interface RetainedTask {
  work: Work;
  catalogue: Catalogue;
  job: Job
}
interface Envelope {
  code?: number;
  msg?: string
}
let retainedTask: RetainedTask | null = null;
const terminal = (job: Job | null) => Boolean(job?.data && ['ready',
    'preserved',
    'failed'].includes(job.data.state));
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
function DetailPoster({
    item,
    titleFallback
  }
  : {
    item: CinemaItem | null;
    titleFallback?: string
  }) {
  const [failed, setFailed] = useState(false);
  useEffect(() => {
      setFailed(false);
    }, [item?.id, item?.poster]);
  const title = item?.title || titleFallback || '作品';
  const usable = !failed && item?.poster && /^https:\/\/image\.tmdb\.org\//.test(item.poster);
  return <figure id="cinemaPoster" class="cinema-poster-frame">
    {usable ? <img src={
      item.poster
    }
    alt={title} loading="lazy" decoding="async" referrerPolicy="no-referrer" onError={
      () => setFailed(true)
    }
    /> : <span class="cinema-poster-placeholder">
      <strong>{title.slice(0, 1)}</strong>
      <small>暂无海报</small>
    </span>}
  </figure>;
}
export default function CinemaPage() {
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
  const [replacement, setReplacement] = useState<Source | null>(null);
  const [reason, setReason] = useState('corrupted');
  const [job, setJob] = useState<Job | null>(initial?.job || null);
  const [parked, setParked] = useState<RetainedTask | null>(null);
  const [playerUrl, setPlayerUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [catalogueBusy, setCatalogueBusy] = useState(false);
  const [sourceBusy, setSourceBusy] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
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
  }
  function detachTask() {
    stopPlayer();
    const snapshot = current.current;
    if (snapshot.job && snapshot.work && snapshot.catalogue && !terminal(snapshot.job)) setParked({
        work: snapshot.work,
        catalogue: snapshot.catalogue,
        job: snapshot.job
      });
    setJob(null);
    if (snapshot.parked && terminal(snapshot.parked.job)) setParked(null);
  }
  function clearSources() {
    generation.current++;
    setSources([]);
    setFiles(null);
    setReplacement(null);
    setSourceNotice({
        text: ''
      });
    setSourceBusy(false);
    setActionBusy(false);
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
          text: '作品范围已确认。选择季集后查源或智能点播。'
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
  async function findSources(): Promise<Source[]> {
    if (!work || catalogueBusy) return [];
    const version = generation.current;
    setSourceBusy(true);
    setSourceNotice({
        text: '正在检索并核验片源…'
      });
    try {
      const data = await cinemaRequest<{
        candidates: Source[];
        partial?: boolean
      }
      >('sources',
        work,
        'sources');
      if (version !== generation.current) return [];
      const rows = data.candidates || [];
      setSources(rows);
      setFiles(null);
      setReplacement(null);
      setSourceNotice({
          text: rows.length ? `${rows.length} 个候选${data.partial ? '，部分搜索节点未完成。' : '。'}` : '当前搜索范围尚未确认有源，可稍后重试或订阅追更。',
          tone: data.partial ? 'warning' : 'info'
        });
      return rows;
    }
    catch (error) {
      if (!isAbort(error) && version === generation.current) setSourceNotice({
          text: errorMessage(error),
          tone: 'error'
        });
      return [];
    }
    finally {
      if (version === generation.current) setSourceBusy(false);
      setActionBusy(false);
    }
  }
  async function start(row: Source,
    version: number,
    replace = false) {
    if (version !== generation.current || actionBusy) return;
    if (replace && !await confirmDialog({
          title: `为《${selectedItem?.title || '当前作品'}》换源？`,
          body: '将使用新片源替换当前选定季集与版本。旧片源只有在新源确认可用、保护检查通过后才会清理；未知写入结果将保留并等待核实。',
          details: [{
              label: '新片源',
              value: row.name
            },
            {
              label: '季集',
              value: work?.media_type === 'tv' ? `第 ${work.season} 季 第 ${work.episode} 集` : '电影'
            },
            {
              label: '版本',
              value: work?.variant || '标准版本'
            },
            {
              label: '原因',
              value: ({
                  corrupted: '原片源无法播放',
                  wrong_episode: '季集不符',
                  dv_color_issue: '杜比视界颜色异常',
                  wrong_audio: '音轨不符',
                  hardcoded_ad: '内嵌广告'
                } as Record<string,
                string>)[reason] || reason
            }
          ],
          confirmText: '确认换用此片源',
          tone: 'danger'
        })) return;
    if (version !== generation.current) return;
    detachTask();
    setActionBusy(true);
    try {
      const data = await cinemaRequest<{
        job: string
      }
      >(replace ? 'replace' : 'add',
        {
          token: row.token,
          ...(replace ? {
              reason
            }
            : {
            })
        },
        'start');
      if (version !== generation.current) return;
      setJob({
          id: data.job,
          title: selectedItem?.title || catalogue?.item.title || '点播任务',
          data: null,
          message: data.msg || '已排队，等待处理。'
        });
      setReplacement(null);
    }
    catch (error) {
      if (!isAbort(error) && version === generation.current) setSourceNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      if (version === generation.current) setActionBusy(false);
    }
  }
  async function expand(row: Source,
    version: number) {
    setSourceBusy(true);
    try {
      const data = await cinemaRequest<{
        files: Source[]
      }
      >('files',
        {
          token: row.token
        },
        'files');
      if (version === generation.current) setFiles(data.files || []);
    }
    catch (error) {
      if (!isAbort(error) && version === generation.current) setSourceNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      if (version === generation.current) setSourceBusy(false);
      setActionBusy(false);
    }
  }
  async function subscribe() {
    if (!work) return;
    const version = generation.current;
    setActionBusy(true);
    try {
      const data = await cinemaRequest<Envelope>('subscribe',
        work,
        'subscribe');
      if (version !== generation.current) return;
      setSourceNotice({
          text: data.msg || '本季已提交追更订阅。',
          tone: 'success'
        });
      setDiscovery(null);
    }
    catch (error) {
      if (!isAbort(error) && version === generation.current) setSourceNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      if (version === generation.current) setActionBusy(false);
    }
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
          message: data.message + (data.cleanup_pending ? '；旧片源清理仍待重试。' : '')
        }
        : previous);
    }
    catch (error) {
      if (!isAbort(error) && current.current.job?.id === id) setJob(previous => previous?.id === id ? {
          ...previous,
          message: errorMessage(error) + ' 可点击刷新状态重试。'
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
            message: data.message + (data.cleanup_pending ? '；旧片源清理仍待重试。' : '')
          }
        }
        : previous);
    }
    catch (error) {
      if (!isAbort(error) && current.current.parked?.job.id === id) setParked(previous => previous?.job.id === id ? {
          ...previous,
          job: {
            ...previous.job,
            message: errorMessage(error) + '；可恢复任务后刷新状态。'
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
    setJob(parked.job);
    setParked(null);
    setCatalogueBusy(false);
  }
  function preview() {
    if (!job?.data?.play_url) return;
    const url = safeCinemaPlayUrl(job.data.play_url);
    if (!url) {
      setNotice({
          text: '服务端试播地址不在同源 /play 入口，已阻止加载；请刷新任务状态或在 Jellyfin 中核实。',
          tone: 'error'
        });
      return;
    }
    setPlayerUrl(url);
  }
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
      if (playerUrl) void player.current?.play().catch(() => setNotice({
            text: '请点击播放器的播放按钮。'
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
  const unavailable = !work || catalogueBusy || work.media_type === 'tv' && !work.episode;
  const version = generation.current;
  function renderSourcesTable(rows: Source[],
    insideFile = false,
    tableId?: string) {
    return <ResponsiveTable<Source> id={tableId} rows={rows} rowKey={row => row.token}
      rowClass={() => 'cinema-source'}
      empty={insideFile ? '没有匹配当前作品和季集的文件。' : '当前搜索范围尚未确认有源。'}
      columns={[
        {
          key: 'name',
          label: '资源名称',
          render: row => <>
            <strong>{row.name}</strong>
            {row.ai_reason && <small class="muted">AI: {row.ai_reason}</small>}
          </>
        },
        {
          key: 'quality',
          label: '画质',
          render: row => row.quality?.level ? <span class="chip">{row.quality.level}</span> : '—'
        },
        {
          key: 'size',
          label: '大小',
          render: row => row.size ? `${number(row.size / 1073741824, 2)} GiB` : '—'
        },
        {
          key: 'actions',
          label: '操作',
          render: row => <div class="row-actions">
            <button type="button" class="button button-primary" disabled={actionBusy || sourceBusy}
              onClick={() => void start(row, version)}>
              <Icon name="play" />{row.reuse_saved ? '播放已存文件' : '立即点播'}
            </button>
            {!row.reuse_saved && !insideFile && <button type="button" class="button-secondary"
              disabled={sourceBusy || actionBusy} onClick={() => void expand(row, version)}>展开包内文件</button>}
            {!row.reuse_saved && <button type="button" class="button-secondary"
              disabled={actionBusy || sourceBusy} onClick={() => setReplacement(row)}>换用此源</button>}
          </div>
        }
      ]} />;
  }
  function renderWorksTable(items: CinemaItem[],
    statusLabel: string,
    statusTone: string,
    emptyText: string,
    tableId: string) {
    return <ResponsiveTable<CinemaItem> id={tableId} rows={items}
      rowKey={item => `${item.media_type}-${item.id}`}
      empty={emptyText}
      columns={[
        {
          key: 'title',
          label: '片名',
          render: item => <button type="button" class="cinema-item" data-id={String(item.id)}
            onClick={() => choose(item)}>
            <span class="cinema-item-title">{item.title}</span>
            {item.overview && <small class="cinema-item-overview muted">{item.overview}</small>}
          </button>
        },
        {
          key: 'type',
          label: '类型',
          render: item => <span class={'chip ' + (item.media_type === 'tv' ? 'watching' : 'done')}>
            <Icon name={item.media_type === 'tv' ? 'tv' : 'film'} />
            {item.media_type === 'tv' ? '剧集' : '电影'}
          </span>
        },
        {
          key: 'year',
          label: '年份',
          render: item => item.year || '—'
        },
        {
          key: 'updated',
          label: '更新日期',
          render: item => item.next_air_date || '—'
        },
        {
          key: 'status',
          label: '状态',
          render: () => <span class={'chip ' + statusTone}>{statusLabel}</span>
        },
        {
          key: 'actions',
          label: '操作',
          render: item => <button type="button" class="button-secondary cinema-row-action"
            aria-label="查看详情" onClick={() => choose(item)}>
            查看<Icon name="chevron" />
          </button>
        }
      ]} />;
  }
  const jellyfin = safePublicUrl(job?.data?.jellyfin_url);
  const discoveryTabs = discovery ? [
    { key: 'saved' as const, label: '已保存', items: discovery.saved || [], tone: 'done', status: '已保存', empty: '暂无已存作品，先搜索一部想看的电影。' },
    { key: 'watching' as const, label: '正在追更', items: discovery.watching || [], tone: 'watching', status: '追更中', empty: '订阅剧集后，在这里查看追更作品。' },
    { key: 'trending' as const, label: '热门影视', items: discovery.trending || [], tone: 'available', status: '热门', empty: discovery.trending_error || '暂无热门片目。' },
  ] : [];
  const activeLibrary = discoveryTabs.find(tab => tab.key === libraryTab) || discoveryTabs[0];
  return <div class="stack">
  <PageHeading title={
    work ? '作品点播' : '查找作品'
  }
  actions={
    <button id="cinemaRefresh" type="button" class="button-secondary" disabled={
      loading
    }
    onClick={
      () => void loadDiscovery()
    }
    ><Icon name="refresh" />刷新片库</button>
  }
  >先确认作品与季集，再选择片源。资源名称中的画质标注仅供参考。</PageHeading>
  {
    !work && <form id="cinemaSearch" class="toolbar" onSubmit={
      search
    }
    >
    <label class="field">电影或剧集名称<input id="cinemaKeyword" type="search" required maxLength={
      100
    }
    placeholder="输入完整片名或原名（按 / 快速聚焦）" autoComplete="off" value={
      keyword
    }
    onInput={
      event => setKeyword(event.currentTarget.value)
    }
    />
    </label>
    <button class="button button-primary" disabled={
      loading
    }
    ><Icon name="search" />查找作品</button>
    <button id="cinemaSmartSearch" type="button" class="button-secondary" disabled={
      loading || !keyword.trim()
    }
    onClick={
      () => void runCinemaSearch(true)
    }
    >AI 扩搜</button>
    <button id="cinemaRawSearch" type="button" class="button-secondary" disabled={
      loading || !keyword.trim()
    }
    onClick={
      () => void rawSearch()
    }
    >直搜网盘</button>
    </form>
  }
  <LocalNotice id="cinemaMessage" value={
    notice
  }
  />
  {
    parked && !job && <aside id="cinemaBackgroundTask" class="section stack">
    <strong>正在处理：《{
      parked.job.title
    }
    》</strong>
    <p>{
      parked.job.message
    }
    </p>
    <div class="toolbar">
    <button type="button" class="button-secondary" onClick={
      restoreTask
    }
    >恢复作品与任务</button>
    <button type="button" class="button-secondary" onClick={
      () => void navigate('#transfers')
    }
    >查看转存任务</button>
    </div>
    </aside>
  }
  {
    !work && <>
    <div id="cinemaBrowseActions" class="toolbar">{
      (searchResults !== null || rawPan !== null) && <button id="cinemaClearSearch" type="button"
        class="button-secondary" onClick={
        () => {
          browse(true);
          if (!discovery) void loadDiscovery();
        }
      }
      ><Icon name="back" />清除搜索，返回推荐片库</button>
    }
    </div>
    {
      searchMeta?.corrected_query && <div id="cinemaCorrectionNotice" class="notice">
        <strong>{searchMeta.correction_source === 'ai' ? 'AI 智能纠错' : '拼音相近匹配'}：</strong>
        <span>将「{searchMeta.original_query}」自动识别为「{searchMeta.corrected_query}」</span>
        {searchMeta.reason && <span> · {searchMeta.reason}</span>}
      </div>
    }
    <div id="cinemaGroups" aria-busy={
      loading
    }
    >{
      rawPan !== null ? <section id="cinemaRawResults" class="section stack">
        <h2>网盘直搜结果（{rawPan.items.length} 条）</h2>
        <ResponsiveTable<RawPanItem> id="cinemaRawTable" rows={rawPan.items}
          rowKey={entry => entry.share_url + entry.name}
          empty="网盘直搜暂未找到相关分享，可更换关键词或检查搜索源活性。"
          columns={[
            {
              key: 'name',
              label: '资源名称',
              render: entry => <strong>{entry.name}</strong>
            },
            {
              key: 'quality',
              label: '画质',
              render: entry => entry.quality?.label || entry.quality?.level ? <span class="chip">{entry.quality?.label || entry.quality?.level}</span> : '—'
            },
            {
              key: 'sources',
              label: '来源',
              render: entry => entry.sources?.join(' / ') || '—'
            },
            {
              key: 'published',
              label: '发布时间',
              render: entry => entry.published_at || '—'
            },
            {
              key: 'actions',
              label: '操作',
              render: entry => {
                const href = safePublicUrl(entry.share_url);
                return href ? <div class="row-actions">
                  <a class="button button-secondary" href={href} target="_blank" rel="noopener noreferrer">
                    <Icon name="external" />打开夸克链接
                  </a>
                  <button type="button" class="button-secondary" onClick={() => {
                    if (typeof navigator !== 'undefined' && navigator.clipboard) {
                      void navigator.clipboard.writeText(href);
                      setNotice({ text: '已复制分享链接。', tone: 'success' });
                    }
                  }}><Icon name="copy" />复制链接</button>
                </div> : '—';
              }
            }
          ]} />
      </section> : searchResults !== null ? <section class="section stack">
        <div class="section-head">
          <h2>搜索结果（{searchResults.length}）</h2>
        </div>
        {renderWorksTable(searchResults, '搜索结果', 'running',
          '没有匹配的作品，可尝试「AI 扩搜」或点击「直搜网盘」跳过片目匹配直接搜源。', 'cinemaSearchTable')}
      </section> : activeLibrary && <section class="section stack">
        <div id="cinemaLibraryTabs" class="cinema-library-tabs" role="tablist" aria-label="片库分类">
          {discoveryTabs.map(tab => <button key={tab.key} id={`cinemaTab-${tab.key}`} type="button" role="tab"
            aria-selected={libraryTab === tab.key} onClick={() => setLibraryTab(tab.key)}>
            {tab.label} {tab.items.length}
          </button>)}
        </div>
        {renderWorksTable(activeLibrary.items, activeLibrary.status, activeLibrary.tone, activeLibrary.empty, 'cinemaLibraryTable')}
        {discovery?.trending_error && libraryTab !== 'trending' && <p class="muted cinema-trending-hint">{discovery.trending_error}</p>}
      </section>
    }
    </div>
    </>
  }
  {
    work && <section id="cinemaWork" class="stack">
    <div class="cinema-detail-toolbar">
      <button id="cinemaBackToLibrary" type="button" class="button-secondary" onClick={
        () => browse()
      }
      ><Icon name="back" />返回片库</button>
      <span class="cinema-breadcrumb muted">片库 / <strong id="cinemaCurrentTitle">{
        selectedItem?.title || '作品详情'
      }</strong></span>
    </div>
    <section class="section cinema-detail-hero">
      <div class="cinema-detail-header">
        <DetailPoster item={selectedItem} titleFallback={catalogue?.item.title} />
        <div class="cinema-detail-summary">
          <h2 id="cinemaTitle">{
            selectedItem?.title || '正在读取作品…'
          }</h2>
          <div id="cinemaMeta">
            <ObiStrip items={
              [{
                  label: '类型',
                  value: work.media_type === 'tv' ? '剧集' : '电影'
                },
                {
                  label: '年份',
                  value: selectedItem?.year || '待确认'
                },
                {
                  label: '当前范围',
                  value: work.media_type === 'tv' ? `第 ${work.season || '—'} 季 · 第 ${work.episode || '—'} 集` : '全片'
                },
                {
                  label: '版本',
                  value: variant || '标准版本'
                }
              ]
            } />
          </div>
          <p id="cinemaOverview" class="muted">{
            selectedItem?.overview || '暂无作品简介。'
          }</p>
        </div>
      </div>
    </section>
    <section class="section stack">
      <h2>播放范围与操作</h2>
      <div class="toolbar">
      <label id="cinemaSeasonLabel" class="field" hidden={
        work.media_type !== 'tv'
      }
      >季<select id="cinemaSeason" disabled={
        catalogueBusy
      }
      value={
        String(work.season ?? '')
      }
      onChange={
        event => void loadCatalogue({
            ...work,
            season: Number(event.currentTarget.value)
          })
      }
      >{
        (catalogue?.seasons || []).map(season => <option key={
            season.number
          }
          value={
            String(season.number)
          }
          selected={
            season.number === work.season
          }
          >{
            season.name || `第 ${season.number} 季`
          }
          </option>)
      }
      </select>
      </label>
      <label class="field">版本<select id="cinemaVariant" disabled={
        catalogueBusy
      }
      value={
        variant
      }
      onChange={
        event => {
          const next = event.currentTarget.value;
          setVariant(next);
          void loadCatalogue({
              ...work,
              variant: next
            });
        }
      }
      >{
        [['',
            '标准版本'],
          ['sdr',
            'SDR'],
          ['dubbed',
            '国语'],
          ['hdr',
            'HDR'],
          ['remux',
            'REMUX']].map(([value,
              label]) => <option value={
            value
          }
          key={
            value
          }
          >{
            label
          }
          </option>)
      }
      </select>
      </label>
      </div>
      <div id="cinemaEpisodes" class="episode-list">{
        (catalogueBusy ? [] : catalogue?.episodes || []).map(episode => <button key={
            episode.number
          }
          type="button"
          disabled={
            !episode.aired || catalogueBusy
          }
          aria-label={
            `第 ${episode.number} 集 ${episode.name || ''}${episode.aired ? '' : ' 尚未播出'}`
          }
          aria-pressed={
            episode.number === work.episode
          }
          onClick={
            () => chooseEpisode(episode)
          }
          >{
            episode.number
          }
          </button>)
      }
      </div>
      <div class="toolbar">
      <button id="cinemaSmart" type="button" class="button button-primary" disabled={
        unavailable || sourceBusy || actionBusy
      }
      onClick={
        () => {
          const scope = generation.current;
          void findSources().then(rows => {
              if (rows.length && scope === generation.current) return start(rows[0],
                scope);
            });
        }
      }
      ><Icon name="play" />智能择源并点播</button>
      <button id="cinemaSourcesButton" type="button" class="button-secondary" disabled={
        unavailable || sourceBusy || actionBusy
      }
      onClick={
        () => void findSources()
      }
      ><Icon name="search" />查找片源</button>
      <button id="cinemaSubscribe" type="button" class="button-secondary" hidden={
        work.media_type !== 'tv'
      }
      disabled={
        unavailable || actionBusy
      }
      onClick={
        () => void subscribe()
      }
      >订阅本季追更</button>
      <button id="cinemaMaintain" type="button" class="button-secondary" onClick={
        () => void maintainWork(selectedItem?.title || '')
      }
      >维护此作品</button>
      </div>
      <LocalNotice id="cinemaSourceMessage" value={
        sourceNotice
      }
      />
      <div id="cinemaSources">{
        sources.length > 0 && renderSourcesTable(sources, false, 'cinemaSourcesTable')
      }
      </div>
    </section>
    {
      files !== null && <section id="cinemaFiles" class="section stack">
      <h2>选择包内文件</h2>
      <div id="cinemaFileList">{
        files.length ? renderSourcesTable(files, true, 'cinemaFilesTable') :
          <p class="empty-state">没有匹配当前作品和季集的文件。</p>
      }
      </div>
      </section>
    }
    {
      replacement && <section id="cinemaReplacement" class="section stack">
      <h2>确认换源</h2>
      <p id="cinemaReplacementTitle">{
        replacement.name
      }
      </p>
      <div class="toolbar">
      <label class="field">换源原因<select id="cinemaReason" value={
        reason
      }
      onChange={
        event => setReason(event.currentTarget.value)
      }
      >{
        [['corrupted',
            '原片源无法播放'],
          ['wrong_episode',
            '季集不符'],
          ['dv_color_issue',
            '杜比视界颜色异常'],
          ['wrong_audio',
            '音轨不符'],
          ['hardcoded_ad',
            '内嵌广告']].map(([value,
              label]) => <option key={
            value
          }
          value={
            value
          }
          >{
            label
          }
          </option>)
      }
      </select>
      </label>
      <button id="cinemaReplace" type="button" class="button button-danger" disabled={
        actionBusy
      }
      onClick={
        () => void start(replacement,
          version,
          true)
      }
      >确认换用此源</button>
      <button id="cinemaCancelReplace" type="button" class="button-secondary" disabled={
        actionBusy
      }
      onClick={
        () => setReplacement(null)
      }
      >取消</button>
      </div>
      </section>
    }
    </section>
  }
    <section id="cinemaTask" class="section stack" hidden={!job}>
      <div class="section-head">
        <h2 id="cinemaTaskTitle">{job?.title || '点播任务'}</h2>
        {job && <span class="chip">{state(job.data?.state || 'queued')} · 任务 {job.id}</span>}
      </div>
      <LocalNotice id="cinemaTaskMessage" value={{
        text: job?.message || '',
        tone: job?.data?.state === 'failed' ? 'error' : 'info',
      }} />
      <div class="toolbar">
        <button id="cinemaRetryStatus" type="button" class="button-secondary" disabled={!job} onClick={() => { if (job) void poll(job.id); }}>刷新状态</button>
        <button id="cinemaPreview" type="button" class="button-secondary"
          hidden={!job?.data || !['ready', 'preserved'].includes(job.data.state) || !job.data.play_url}
          onClick={preview}>网页试播</button>
        <a id="cinemaJellyfin" class="button button-secondary"
          hidden={!job?.data || !['ready', 'preserved'].includes(job.data.state) || !jellyfin}
          href={jellyfin} target="_blank" rel="noopener noreferrer">在 Jellyfin 播放</a>
      </div>
      <video ref={player} id="cinemaPlayer" class="cinema-player" controls playsInline
        hidden={!playerUrl} src={playerUrl || undefined} />
    </section>
  </div>;
}
