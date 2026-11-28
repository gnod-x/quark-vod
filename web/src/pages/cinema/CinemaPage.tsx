import { useEffect, useRef, useState } from 'preact/hooks';
import { BASE } from '../../core/base';
import { usePageScope } from '../../core/hooks';
import { backgroundJob, session } from '../../state/session';
import { navigate } from '../../state/router';
import { maintainWork } from '../../state/workspace';
import { confirmDialog } from '../../state/dialog';
import { ObiStrip } from '../../components/ObiStrip';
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
    level?: string
  };
  size?: number;
  reuse_saved?: boolean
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
function PosterImage({
    item
  }
  : {
    item: CinemaItem
  }) {
  const [failed, setFailed] = useState(false);
  const usable = !failed && item.poster && /^https:\/\/image\.tmdb\.org\//.test(item.poster);
  return usable ? <img src={
    item.poster
  }
  alt="" loading="lazy" referrerPolicy="no-referrer" onError={
    () => setFailed(true)
  }
  /> : <span class="cinema-poster-placeholder">{
    item.title
  }
  </span>;
}
export default function CinemaPage() {
  const { request } = usePageScope();
  const initial = retainedTask && backgroundJob.value?.id === retainedTask.job.id ? retainedTask : null;
  const [discovery, setDiscovery] = useState<Discovery | null>(null);
  const [searchResults, setSearchResults] = useState<CinemaItem[] | null>(null);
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
      setKeyword('');
    }
    setNotice({
        text: clearSearch || searchResults === null ? '选择作品，或输入片名开始查找。' : '搜索结果已保留，可继续选择作品。'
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
      setSearchResults(null);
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
  async function search(event: Event) {
    event.preventDefault();
    browse();
    const list = ++listGeneration.current;
    setLoading(true);
    setNotice({
        text: '正在查找作品…'
      });
    try {
      const data = await cinemaRequest<{
        data: CinemaItem[]
      }
      >('search?kw=' + encodeURIComponent(keyword.trim()),
        undefined,
        'list');
      if (list !== listGeneration.current) return;
      setSearchResults(data.data || []);
      setNotice({
          text: `${data.data?.length || 0} 个片目。`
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
  const unavailable = !work || catalogueBusy || work.media_type === 'tv' && !work.episode;
  const version = generation.current;
  function sourceRow(row: Source,
    insideFile = false) {
    return <article class="cinema-source" key={
      row.token
    }
    >
    <h3>{
      row.name
    }
    </h3>
    <p class="muted">{
      [row.quality?.level,
        row.size ? `${number(row.size / 1073741824, 2)} GiB` : ''].filter(Boolean).join(' · ')
    }
    </p>
    <div class="toolbar">
    <button class="button button-primary" disabled={
      actionBusy || sourceBusy
    }
    onClick={
      () => void start(row,
        version)
    }
    >{
      row.reuse_saved ? '播放已存文件' : '立即点播'
    }
    </button>{
      !row.reuse_saved && !insideFile && <button disabled={
        sourceBusy || actionBusy
      }
      onClick={
        () => void expand(row,
          version)
      }
      >展开包内文件</button>
    }
    {
      !row.reuse_saved && <button disabled={
        actionBusy || sourceBusy
      }
      onClick={
        () => setReplacement(row)
      }
      >换用此源</button>
    }
    </div>
    </article>;
  }
  function posters(title: string,
    items: CinemaItem[],
    emptyText: string) {
    return <section class="section">
    <h2>{
      title
    }
    </h2>
    <div class="cinema-posters">{
      items.map(item => <button type="button" class="cinema-poster" key={
          `${item.media_type}-${item.id}`
        }
        onClick={
          () => choose(item)
        }
        >
        <PosterImage item={
          item
        }
        />
        <strong>{
          item.title
        }
        </strong>
        <small>{
          [item.year,
            item.next_air_date ? `更新 ${item.next_air_date}` : ''].filter(Boolean).join(' · ')
        }
        </small>
        </button>)
    }
    {
      !items.length && <p class="empty-state">{
        emptyText
      }
      </p>
    }
    </div>
    </section>;
  }
  const jellyfin = safePublicUrl(job?.data?.jellyfin_url);
  return <div class="stack">
  <PageHeading title={
    work ? '作品点播' : '查找作品'
  }
  actions={
    <button id="cinemaRefresh" disabled={
      loading
    }
    onClick={
      () => void loadDiscovery()
    }
    >刷新片库</button>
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
    placeholder="输入完整片名或原名" autoComplete="off" value={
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
    >查找作品</button>
    </form>
  }
  <LocalNotice id="cinemaMessage" value={
    notice
  }
  />
  {
    parked && !job && <aside id="cinemaBackgroundTask" class="section">
    <strong>正在处理：《{
      parked.job.title
    }
    》</strong>
    <p>{
      parked.job.message
    }
    </p>
    <div class="toolbar">
    <button onClick={
      restoreTask
    }
    >恢复作品与任务</button>
    <button onClick={
      () => void navigate('#transfers')
    }
    >查看转存任务</button>
    </div>
    </aside>
  }
  {
    !work && <>
    <div id="cinemaBrowseActions" class="toolbar">{
      searchResults !== null && <button id="cinemaClearSearch" onClick={
        () => {
          browse(true);
          if (!discovery) void loadDiscovery();
        }
      }
      >清除搜索，返回推荐片库</button>
    }
    </div>
    <div id="cinemaGroups" aria-busy={
      loading
    }
    >{
      searchResults !== null ? posters('搜索结果',
        searchResults,
        '没有匹配的作品，请尝试完整片名或原名。') : discovery && <>{
        posters('已保存',
          discovery.saved || [],
          '暂无已存作品，先搜索一部想看的电影。')
      }
      {
        posters('正在追更',
          discovery.watching || [],
          '订阅剧集后，在这里查看追更作品。')
      }
      {
        posters('热门影视',
          discovery.trending || [],
          discovery.trending_error || '暂无热门片目。')
      }
      </>
    }
    </div>
    </>
  }
  {
    work && <section id="cinemaWork" class="stack">
    <div class="cinema-detail-toolbar toolbar">
    <button id="cinemaBackToLibrary" onClick={
      () => browse()
    }
    >返回片库</button>
    <span id="cinemaCurrentTitle" class="muted">{
      selectedItem?.title
    }
    </span>
    </div>
    <h2 id="cinemaTitle">{
      selectedItem?.title || '正在读取作品…'
    }
    </h2>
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
    }
    />
    </div>
    <p id="cinemaOverview" class="muted">{
      selectedItem?.overview || '暂无作品简介。'
    }
    </p>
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
    <button id="cinemaSmart" class="button button-primary" disabled={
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
    >智能择源并点播</button>
    <button id="cinemaSourcesButton" disabled={
      unavailable || sourceBusy || actionBusy
    }
    onClick={
      () => void findSources()
    }
    >查找片源</button>
    <button id="cinemaSubscribe" hidden={
      work.media_type !== 'tv'
    }
    disabled={
      unavailable || actionBusy
    }
    onClick={
      () => void subscribe()
    }
    >订阅本季追更</button>
    <button id="cinemaMaintain" onClick={
      () => void maintainWork(selectedItem?.title || '')
    }
    >维护此作品</button>
    </div>
    <LocalNotice id="cinemaSourceMessage" value={
      sourceNotice
    }
    />
    <div id="cinemaSources">{
      sources.map(row => sourceRow(row))
    }
    </div>{
      files !== null && <section id="cinemaFiles">
      <h2>选择包内文件</h2>
      <div id="cinemaFileList">{
        files.map(row => sourceRow(row,
            true))
      }
      {
        !files.length && <p class="empty-state">没有匹配当前作品和季集的文件。</p>
      }
      </div>
      </section>
    }
    {
      replacement && <section id="cinemaReplacement" class="section">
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
      <button id="cinemaReplace" class="button button-danger" disabled={
        actionBusy
      }
      onClick={
        () => void start(replacement,
          version,
          true)
      }
      >确认换用此源</button>
      <button id="cinemaCancelReplace" disabled={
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
      <h2 id="cinemaTaskTitle">{job?.title || '点播任务'}</h2>
      <LocalNotice id="cinemaTaskMessage" value={{
        text: job?.message || '',
        tone: job?.data?.state === 'failed' ? 'error' : 'info',
      }} />
      {job && <span class="chip">{state(job.data?.state || 'queued')} · 任务 {job.id}</span>}
      <div class="toolbar">
        <button id="cinemaRetryStatus" disabled={!job} onClick={() => { if (job) void poll(job.id); }}>刷新状态</button>
        <button id="cinemaPreview"
          hidden={!job?.data || !['ready', 'preserved'].includes(job.data.state) || !job.data.play_url}
          onClick={preview}>网页试播</button>
        <a id="cinemaJellyfin"
          hidden={!job?.data || !['ready', 'preserved'].includes(job.data.state) || !jellyfin}
          href={jellyfin} target="_blank" rel="noopener noreferrer">在 Jellyfin 播放</a>
      </div>
      <video ref={player} id="cinemaPlayer" class="cinema-player" controls playsInline
        hidden={!playerUrl} src={playerUrl || undefined} />
    </section>
  </div>;
}
