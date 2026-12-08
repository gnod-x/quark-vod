import { useRef, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import { ResponsiveTable } from '../../components/ResponsiveTable';
import { ObiStrip } from '../../components/ObiStrip';
import { ReportViewer } from '../../components/ReportViewer';
import { BusinessDialog } from '../../components/BusinessDialog';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { LocalNotice, PageHeading, errorMessage, isAbort, number, type NoticeState } from './pageSupport';
interface Candidate {
  name: string;
  source: string;
  engine?: string;
  year?: number;
  score: number;
  qualified?: boolean;
  is_4k_hint: boolean
}
interface SearchDebug {
  configured?: boolean;
  partial?: boolean;
  total_candidates: number;
  qualified_count?: number;
  elapsed_sec?: number;
  locked_share?: {
    url: string;
    is_4k: boolean;
    title: string
  }
  | null;
  query?: {
    raw_title: string;
    clean_title: string;
    cat: string;
    season: number;
    episode: number
  };
  candidates: Candidate[]
}
interface CookieResult {
  cookie_alive: boolean
}
export default function ToolsPage() {
  const { request } = usePageScope();
  const [busy, setBusy] = useState('');
  const [dialog, setDialog] = useState<'report' | 'search' | null>(null);
  const [reportTitle, setReportTitle] = useState('诊断报告');
  const reportOrigin = useRef<HTMLElement | null>(null);
  const searchOrigin = useRef<HTMLElement | null>(null);
  const [reportNotice, setReportNotice] = useState<NoticeState>({ text: '' });
  const [searchStarted, setSearchStarted] = useState(false);
  const [cookie, setCookie] = useState('');
  const [cookieNotice, setCookieNotice] = useState<NoticeState>({ text: '' });
  const [title, setTitle] = useState('');
  const [cat, setCat] = useState('');
  const [season, setSeason] = useState('0');
  const [episode, setEpisode] = useState('0');
  const [result, setResult] = useState<SearchDebug | null>(null);
  const [report, setReport] = useState<unknown>(null);
  const [notice, setNotice] = useState<NoticeState>({
      text: ''
    });
  const [searchNotice, setSearchNotice] = useState<NoticeState>({
      text: '搜索不等于已验证可播，不会自动转存。'
    });
  async function action(key: string,
    run: () => Promise<void>) {
    if (busy) return;
    if (key === 'probe' || key === 'heal') {
      setDialog('report');
      setReport(null);
      setReportTitle(key === 'probe' ? '网盘连接与写权限' : '自愈巡检');
      setNotice({ text: '正在核验，请稍候…' });
      setReportNotice({ text: '正在核验，请稍候…' });
    }
    setBusy(key);
    try {
      await run();
    }
    catch (error) {
      if (!isAbort(error)) {
        if (key === 'probe' || key === 'heal') setReportNotice({ text: errorMessage(error), tone: 'error' });
        if (key === 'cookie') setCookieNotice({ text: errorMessage(error), tone: 'error' });
        setNotice({
          text: errorMessage(error),
          tone: 'error'
        });
      }
    }
    finally {
      setBusy('');
    }
  }
  async function probe(origin: HTMLElement) {
    reportOrigin.current = origin;
    if (!await confirmDialog({
          title: '验证网盘连接与写权限？',
          body: '将检查当前夸克账号、读取与转存能力，可能创建后删除一个独立测试文件；测试不操作现有媒体文件。',
          details: [{
              label: '对象',
              value: '当前服务端配置的网盘账号与点播写入目录'
            },
            {
              label: '可能写入',
              value: '独立测试文件，测试后尝试删除'
            }
          ],
          confirmText: '开始连接与写权限验证',
          tone: 'normal'
        })) return;
    await action('probe',
      async () => {
        const data = await request<unknown>('/api/admin/capability/probe',
          {
            method: 'POST',
            sequenceKey: 'probe'
          });
        setReport(data);
        setReportNotice({ text: '网盘连接与写权限验证已完成，请核对报告与运行概览。', tone: 'success' });
        setNotice({
            text: '网盘连接与写权限验证已完成，请核对报告与运行概览。',
            tone: 'success'
          });
        notify('网盘验证已完成。',
          'success');
      });
  }
  async function heal(origin: HTMLElement) {
    reportOrigin.current = origin;
    if (!await confirmDialog({
          title: '执行全库自愈巡检？',
          body: '将核查已上架 STRM 和保存状态；只有维护开关开启、保护信息可确认且无人播放时，才修复允许的失效入口。未知状态会停止修改。',
          details: [{
              label: '范围',
              value: '已登记媒体库与转存状态'
            },
            {
              label: '风险',
              value: '可能修复入口；不会绕过观看与收藏保护'
            }
          ],
          confirmText: '开始受保护的自愈巡检',
          tone: 'normal'
        })) return;
    await action('heal',
      async () => {
        setReport(await request<unknown>('/api/admin/selfheal',
            {
              method: 'POST',
              sequenceKey: 'heal'
            }));
        setReportNotice({ text: '自愈巡检已返回，请核对实际修复与暂缓项。', tone: 'success' });
        setNotice({
            text: '自愈巡检已返回，请核对实际修复与暂缓项。',
            tone: 'success'
          });
      });
  }
  async function saveCookie(event: Event) {
    event.preventDefault();
    if (busy) return;
    const value = cookie;
    setCookie('');
    await action('cookie',
      async () => {
        const data = await request<CookieResult>('/api/admin/cookie',
          {
            method: 'POST',
            body: JSON.stringify({
                cookie: value
              }),
            sequenceKey: 'cookie'
          });
        const cookieValue: NoticeState = {
            text: data.cookie_alive ? '账号凭据已更新并验证。' : '凭据已更新，但验证未通过，请检查服务端诊断。',
            tone: data.cookie_alive ? 'success' : 'error'
          };
        setCookieNotice(cookieValue);
        setNotice(cookieValue);
      });
  }
  async function search(event: Event) {
    event.preventDefault();
    if (busy) return;
    searchOrigin.current = event instanceof SubmitEvent && event.submitter instanceof HTMLElement
      ? event.submitter : document.querySelector('#searchForm button');
    setDialog('search');
    setSearchStarted(true);
    setResult(null);
    setSearchNotice({
        text: '正在搜索并核验身份证据…'
      });
    await action('search',
      async () => {
        try {
          const data = await request<SearchDebug>('/api/admin/search-debug?' + new URLSearchParams({
                title: title.trim(),
                cat: cat.trim(),
                season,
                episode
              }),
            {
              sequenceKey: 'search-debug'
            });
          setResult(data);
          setSearchNotice({
              text: data.configured === false ? '尚未配置有效搜索源。' : `${number(data.total_candidates || 0, 0)} 个候选 · ${data.partial ? '部分请求未完成，不代表全网无源' : '当前范围搜索完成'}`,
              tone: data.partial ? 'warning' : 'info'
            });
        }
        catch (error) {
          if (!isAbort(error)) setSearchNotice({
              text: errorMessage(error),
              tone: 'error'
            });
        }
      });
  }
  return <div class="stack settings-page tools-page">
  <PageHeading title="账号与诊断">主动核验账号、受保护修复与搜索证据。诊断结果不代替真实设备播放验收。</PageHeading>
  <LocalNotice id="toolsMessage" value={
    notice
  }
  />
  <section class="section">
<div class="section-head"><div><h2>账号连接</h2><p>按需核验权限、修复入口或更新凭据。</p></div></div>
  <div class="split">
  <div class="stack diagnostic-actions">
  <div class="diagnostic-action"><h3>网盘连接与写权限</h3>
  <p class="muted">检查账号、读取与转存权限。可能创建并删除独立测试文件。</p>
  <button id="probe" disabled={
    Boolean(busy)
  }
  onClick={
    event => void probe(event.currentTarget)
  }
  >验证连接与写权限</button>
  </div><div class="diagnostic-action"><h3>自愈巡检</h3>
  <p class="muted">核查已上架 STRM 与保存状态，所有修复继续遵守维护开关和播放保护。</p>
  <button id="heal" disabled={
    Boolean(busy)
  }
  onClick={
    event => void heal(event.currentTarget)
  }
  >执行自愈检查</button>
  </div></div>
  <DialogDisclosure id="cookieEditor" title="更新夸克 Cookie">
  <LocalNotice id="cookieEditorMessage" value={cookieNotice} />
  <form id="cookieForm" class="stack" onSubmit={
    saveCookie
  }
  >
  <label class="field">新的 Cookie<textarea id="cookie" required rows={
    5
  }
  autoComplete="off" autoCapitalize="off" spellcheck={
    false
  }
  value={
    cookie
  }
  onInput={
    event => setCookie(event.currentTarget.value)
  }
  />
  </label>
  <p class="muted">提交立即清空输入；不会保存在浏览器。失败后请重新粘贴。</p>
  <button class="button-secondary" disabled={
    Boolean(busy)
  }
  >更新并验证账号</button>
  </form>
  </DialogDisclosure>
  </div>{
    reportNotice.text && <button id="diagnosticLastResult" type="button" class="button-secondary"
      onClick={event => { reportOrigin.current = event.currentTarget; setDialog('report'); }}>查看最近诊断报告</button>
  }
  </section>
  <section class="section diagnostic-search">
  <div class="section-head"><h2>搜索与五维评分诊断</h2></div>
  <p class="muted">核对作品身份、来源、年份、达标评分与画质名称线索。画质名称不等于已验证 4K。</p>
  <form id="searchForm" class="form-grid diagnostic-form" onSubmit={
    search
  }
  >
  <label class="field">作品标题<input id="searchTitle" required value={
    title
  }
  onInput={
    event => setTitle(event.currentTarget.value)
  }
  />
  </label>
  <label class="field">分类<input id="searchCategory" value={
    cat
  }
  onInput={
    event => setCat(event.currentTarget.value)
  }
  placeholder="如 国产剧集" />
  </label>
  <label class="field">季<input id="searchSeason" type="number" min="0" value={
    season
  }
  onInput={
    event => setSeason(event.currentTarget.value)
  }
  />
  </label>
  <label class="field">集<input id="searchEpisode" type="number" min="0" value={
    episode
  }
  onInput={
    event => setEpisode(event.currentTarget.value)
  }
  />
  </label>
  <button class="button button-primary" disabled={
    Boolean(busy)
  }
  >搜索并查看证据</button>
  </form>
  {searchStarted && <button id="searchLastResult" type="button" class="button-secondary"
    onClick={event => { searchOrigin.current = event.currentTarget; setDialog('search'); }}>
    查看最近搜索证据{result ? ` · ${number(result.total_candidates, 0)} 个候选` : ''}
  </button>}
  {dialog === 'search' && <BusinessDialog id="searchEvidenceDialog" titleId="searchEvidenceTitle"
    title="搜索与五维评分证据" closeId="searchEvidenceClose" onClose={() => setDialog(null)}
    returnFocus={searchOrigin.current} fallbackFocus={() => document.getElementById('searchLastResult')}>
  <LocalNotice id="searchState" value={
    searchNotice
  }
  />
  {
    result && <>
    <ObiStrip items={
      [{
          label: '候选总数',
          value: number(result.total_candidates,
            0)
        },
        {
          label: '达标 ≥30 分',
          value: number(result.qualified_count ?? result.candidates.filter(row => row.qualified ?? row.score >= 30).length,
            0)
        },
        {
          label: '请求耗时',
          value: `${number(result.elapsed_sec, 2)} 秒`
        }
      ]
    }
    />{
      result.locked_share && <LocalNotice id="searchLockedSource" value={
        {
          text: `当前已锁定源：${result.locked_share.title || '已登记分享'} · ${result.locked_share.is_4k ? '已锁定 4K 来源' : '已有锁源'}。搜索候选不会自动替换锁定源。`,
          tone: 'warning'
        }
      }
      />
    }
    </>
  }
  <ResponsiveTable<Candidate> id="searchRows" rows={
    result?.candidates || []
  }
  rowKey={
    row => `${row.source}-${row.name}-${row.score}`
  }
  loading={
    busy === 'search'
  }
  empty="当前搜索范围没有候选，可调整片名或检查节点健康度。" columns={
    [
      {
        key: 'name',
        label: '候选名称',
        render: row => <strong>{
          row.name
        }
        </strong>
      },
      {
        key: 'source',
        label: '来源',
        render: row => <>{
          row.source
        }
        <small class="muted">{
          row.engine || '引擎未返回'
        }
        </small>
        </>
      },
      {
        key: 'year',
        label: '年份',
        render: row => row.year || '待确认'
      },
      {
        key: 'score',
        label: '身份评分',
        render: row => <span class={
          `chip ${(row.qualified ?? row.score >= 30) ? 'good' : 'warning'}`
        }
        >{
          number(row.score)
        }
        · {
          (row.qualified ?? row.score >= 30) ? '达标' : '未达标'
        }
        </span>
      },
      {
        key: 'quality',
        label: '画质名称提示',
        render: row => row.is_4k_hint ? '4K 名称提示，待实际验证' : '未确认 4K'
      },
    ]
  }
  />
  </BusinessDialog>}
  </section>
  {dialog === 'report' && <BusinessDialog id="diagnosticReportDialog" titleId="diagnosticReportTitle"
    title={reportTitle} closeId="diagnosticReportClose" onClose={() => setDialog(null)}
    returnFocus={reportOrigin.current} fallbackFocus={() => document.getElementById('diagnosticLastResult')}>
    <LocalNotice id="diagnosticReportMessage" value={reportNotice} />
    {report !== null && <ReportViewer value={report} />}
    <p class="muted">关闭只收起报告，正在执行的检查仍会继续。返回页面后可再次查看结果。</p>
  </BusinessDialog>}
  </div>;
}
