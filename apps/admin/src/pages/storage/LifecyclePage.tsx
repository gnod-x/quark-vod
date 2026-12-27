import { useEffect, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { bytes, number } from '../../core/format';
import { ResponsiveTable } from '../../components/ResponsiveTable';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import { LocalNotice, PageHeading, date, errorMessage, isAbort, type NoticeState } from '../settings/pageSupport';

const endpoint = '/api/admin/lifecycle';

interface Registration {
  transfer_id: number;
  title: string;
  cat: string;
  file_size?: number;
  protections?: string[];
}

interface Expiry extends Registration {
  id: number;
  due_at: number;
}

interface Pin {
  id?: number;
  cat: string;
  title: string;
  reason: string;
  pinned_at: number;
}

interface Ban {
  source_url: string;
  reason: string;
  expires_at: number;
}

interface LifecycleData {
  queue: Expiry[];
  pins: Pin[];
  bans: Ban[];
  summary?: {
    saved: number;
    saved_bytes: number;
    queued_bytes: number;
    queued: number;
    due: number;
    checked: number;
    protected: number;
    unresolved: number;
    replaced: number;
    owners: Record<string, number>;
  };
  unresolved?: { id: number; title: string; successor: number | null; save_started_at: number | null }[];
  protected?: Registration[];
}

type LifecycleAction =
  | { action: 'extend'; id: number }
  | ({ action: 'pin' | 'unpin' } & Pick<Pin, 'id' | 'cat' | 'title'>)
  | { action: 'ban' | 'unban'; source_url: string };

const protectionNames: Record<string, string> = {
  missing: '缺少归属记录',
  unreadable: '归属记录不可读',
  incomplete: '文件标识不完整',
  unchecked: '账号尚未核验',
  mismatch: '账号、目录或文件不符',
  unresolved: '保存结果待确认',
  pinned: '作品已置顶',
  recent: '近 6 小时内访问过',
};

const pinReasons: Record<string, string> = {
  manual: '手动置顶',
  favorited: '收藏',
  manual_add: '手动入库',
  preheated: '自动预热',
  played: '观看标记',
  subscribed: '追更订阅',
};

function protectionText(row: Registration) {
  if (!row.protections) return '尚未核查';
  return row.protections.map(code => protectionNames[code] || '待核验').join('、') || '本地归属相符，清理前仍需核验';
}

function remaining(timestamp: number) {
  const hours = Math.ceil((timestamp * 1000 - Date.now()) / 3600000);
  if (hours <= 0) return '已到期，待保护核查';
  return hours < 24 ? `${hours} 小时` : `${Math.ceil(hours / 24)} 天`;
}

function shareLabel(item: Ban) {
  return item.source_url.replace(/[?#].*$/, '');
}

function jumpToSection(id: string) {
  const target = document.getElementById(id);
  const anchors = document.getElementById('lifecycleAnchors');
  if (!target || !anchors) return;
  const stickyTop = Number.parseFloat(getComputedStyle(anchors).top) || 0;
  const top = window.scrollY + target.getBoundingClientRect().top - stickyTop - anchors.offsetHeight - 12;
  window.scrollTo({ top: Math.max(0, top), behavior: 'instant' });
}

function LifecycleSummary({ data }: { data: LifecycleData }) {
  const { summary } = data;
  return <>
    <dl class="metrics-strip metrics-grid" aria-label="到期与保护摘要">
      <div><dt>到期队列</dt><dd>{number(summary?.queued, 0)}</dd></div>
      <div><dt>已到期待核查</dt><dd>{number(summary?.due, 0)}</dd></div>
      <div><dt>队列登记大小</dt><dd>{bytes(summary?.queued_bytes)}</dd></div>
      <div><dt>保存结果待确认</dt><dd>{number(summary?.unresolved, 0)}</dd></div>
    </dl>
    {summary && <div class="section-head">
      <div>
        <h2>本地登记与保护</h2>
        <p>已保存 {summary.saved} 条，共 {bytes(summary.saved_bytes)}。大小按本地记录统计，实际占用和可释放空间需在网盘核实。</p>
        <p>本次核查 {summary.checked} 条，{summary.owners.missing ?? 0} 条缺少归属记录。
          {summary.saved > summary.checked && '单次最多核查 500 条，优先检查到期队列。'}
        </p>
      </div>
      <div class="row-actions">
        <DialogDisclosure id="registrationProtection" title="本地保护原因" label={`受保护 ${summary.protected} 条`}>
          <p class="muted">仅检查本地记录。执行清理前还会核对网盘对象、收藏和观看进度。</p>
          <dl class="structured-report">
            {data.protected?.map(row => <div key={row.transfer_id}>
              <dt>#{row.transfer_id} · {row.title}</dt>
              <dd>{protectionText(row)} · {bytes(row.file_size)}</dd>
            </div>)}
          </dl>
          {!summary.protected && <p>本次核查未发现本地保护标记。</p>}
        </DialogDisclosure>
        <DialogDisclosure id="unresolvedSaves" title="待确认的保存" label={`待确认 ${summary.unresolved} 条`}>
          <p>{summary.unresolved - summary.replaced} 条没有后继发布记录，{summary.replaced} 条已有替代任务。
            替代任务只说明新入口曾发布，原文件仍需单独核验。</p>
          {summary.unresolved > (data.unresolved?.length ?? 0) && <p>优先显示没有后继的前 500 条记录。</p>}
          <dl class="structured-report">
            {data.unresolved?.map(row => <div key={row.id}>
              <dt>#{row.id} · {row.title}</dt>
              <dd>
                {row.successor ? `后继任务 #${row.successor}` : '暂无后继任务'} · {
                  row.save_started_at ? date(row.save_started_at) : '缺少保存时间，请人工核验'
                }
              </dd>
            </div>)}
          </dl>
        </DialogDisclosure>
      </div>
    </div>}
  </>;
}

export default function LifecyclePage() {
  const { request } = usePageScope();
  const [data, setData] = useState<LifecycleData>({ queue: [], pins: [], bans: [] });
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<NoticeState>({ text: '' });
  const [pinNotice, setPinNotice] = useState<NoticeState>({ text: '' });
  const [banNotice, setBanNotice] = useState<NoticeState>({ text: '' });
  const [category, setCategory] = useState('');
  const [title, setTitle] = useState('');
  const [url, setUrl] = useState('');

  function feedback(action: LifecycleAction['action'], value: NoticeState) {
    setNotice(value);
    if (action === 'pin') setPinNotice(value);
    if (action === 'ban') setBanNotice(value);
  }

  async function load() {
    try {
      setData(await request<LifecycleData>(endpoint));
    } catch (error) {
      if (!isAbort(error)) setNotice({ text: errorMessage(error), tone: 'error' });
    }
  }

  useEffect(() => {
    void load();
  }, []);

  async function mutate(body: LifecycleAction, message: string) {
    if (busy) return;
    setBusy(true);
    try {
      await request(endpoint, { method: 'POST', body: JSON.stringify(body) });
      feedback(body.action, { text: message, tone: 'success' });
      notify(message, 'success');
      if (body.action === 'pin') setTitle('');
      if (body.action === 'ban') setUrl('');
      await load();
    } catch (error) {
      if (!isAbort(error)) feedback(body.action, { text: errorMessage(error), tone: 'error' });
    } finally {
      setBusy(false);
    }
  }

  async function unpin(item: Pin) {
    const accepted = await confirmDialog({
      title: `取消《${item.title}》的保护标记？`,
      body: '取消后，此作品可能进入正常到期与配额清理。此操作不会立即删除文件。请确认不再需要这条保护。',
      details: [
        { label: '作品', value: item.title },
        { label: '分类', value: item.cat },
        { label: '保护来源', value: pinReasons[item.reason] || item.reason },
        ...(item.id ? [{ label: '保护标记', value: `#${item.id}` }] : []),
      ],
      confirmText: '取消此作品保护',
      tone: 'danger',
    });
    if (!accepted) return;
    await mutate({
      action: 'unpin',
      cat: item.cat,
      title: item.title,
      ...(typeof item.id === 'number' && item.id > 0 ? { id: item.id } : {}),
    }, '作品保护标记已取消。');
  }

  async function unban(item: Ban) {
    const accepted = await confirmDialog({
      title: '解除这个分享的拉黑？',
      body: '解除后，该分享可重新进入后续搜源候选。请确认原有身份、播放或广告问题已经核实。',
      details: [
        { label: '分享', value: shareLabel(item) },
        { label: '原原因', value: item.reason || '未记录' },
      ],
      confirmText: '解除此分享拉黑',
      tone: 'danger',
    });
    if (accepted) {
      await mutate({ action: 'unban', source_url: item.source_url }, '该分享已从黑名单移除。');
    }
  }

  function ban() {
    const source = url.trim();
    if (!/^https:\/\/pan\.quark\.cn\/s\/[A-Za-z0-9]+(?:[/?#]|$)/.test(source)) {
      feedback('ban', { text: '请填写有效的夸克分享链接。', tone: 'error' });
      return;
    }
    void mutate({ action: 'ban', source_url: source }, '该分享已拉黑。');
  }

  return <div class="stack lifecycle-page">
    <PageHeading title="到期与保护" actions={
      <button id="refreshLifecycle" disabled={busy} onClick={() => void load()}>刷新保护状态</button>
    }>
      查看到期队列、作品保护与坏源黑名单。所有清理仍受播放与保护核验约束。
    </PageHeading>
    <LocalNotice id="lifecycleMessage" value={notice} />
    <LifecycleSummary data={data} />
    <nav id="lifecycleAnchors" class="lifecycle-anchor-nav" aria-label="到期与保护分区">
      <button type="button" onClick={() => jumpToSection('lifecycleExpiry')}>到期队列</button>
      <button type="button" onClick={() => jumpToSection('lifecyclePins')}>作品保护</button>
      <button type="button" onClick={() => jumpToSection('lifecycleBans')}>坏源黑名单</button>
    </nav>

    <section id="lifecycleExpiry" class="section">
      <div class="section-head">
        <div>
          <h2>到期队列</h2>
          <p>到期后仍需核查观看、收藏与写入保护。
            {data.summary && data.summary.queued > data.queue.length &&
              `共 ${data.summary.queued} 条，已列出 ${data.queue.length} 条可关联的登记记录。`}
          </p>
        </div>
      </div>
      <ResponsiveTable<Expiry>
        id="expiryRows" rows={data.queue} rowKey={row => String(row.id)}
        empty="目前没有待到期清理任务。"
        columns={[
          {
            key: 'work', label: '作品',
            render: row => <>
              <strong>{row.title}</strong>
              <small class="muted">{row.cat} · 任务 #{row.transfer_id} · 到期项 #{row.id}</small>
            </>,
          },
          {
            key: 'date', label: '计划到期',
            render: row => <>
              {date(row.due_at)}
              <small class="muted">{bytes(row.file_size)} · {protectionText(row)}</small>
            </>,
          },
          {
            key: 'remaining', label: '剩余时间',
            render: row => <span class={'chip ' + (row.due_at * 1000 <= Date.now() ? 'warning' : 'pending')}>
              {remaining(row.due_at)}
            </span>,
          },
          {
            key: 'actions', label: '操作',
            render: row => <button disabled={busy} onClick={() => void mutate(
              { action: 'extend', id: row.id }, `《${row.title}》的到期时间已延期 7 天。`
            )}>延期 7 天</button>,
          },
        ]}
      />
    </section>

    <section id="lifecyclePins" class="section">
      <div class="section-head">
        <div>
          <h2>作品保护</h2>
          <p>以分类和准确片名登记保护。</p>
        </div>
        <span class="chip watching">{data.pins.length} 部受保护</span>
      </div>
      <DialogDisclosure id="pinEditor" title="新增作品保护" label="保护作品">
        <p class="muted">手动保护会忽略片名末尾的年份，同一分类下的同名作品都会受保护。关闭后保留本页输入。</p>
        <LocalNotice id="pinEditorMessage" value={pinNotice} />
        <form id="pinForm" class="toolbar" onSubmit={event => {
          event.preventDefault();
          void mutate({ action: 'pin', cat: category.trim(), title: title.trim() }, '作品已手动置顶。');
        }}>
          <label class="field">分类
            <input id="pinCategory" required value={category} placeholder="如 国产剧集"
              onInput={event => setCategory(event.currentTarget.value)} />
          </label>
          <label class="field">准确片名
            <input id="pinTitle" required value={title} onInput={event => setTitle(event.currentTarget.value)} />
          </label>
          <button class="button-secondary" disabled={busy}>保护此作品</button>
        </form>
      </DialogDisclosure>
      <ResponsiveTable<Pin>
        id="pinRows" rows={data.pins}
        rowKey={row => row.id ? String(row.id) : `${row.cat}-${row.title}`}
        empty="尚无保护标记。可按分类和准确片名手动置顶。"
        columns={[
          {
            key: 'work', label: '作品',
            render: row => <>
              <strong>{row.title}</strong>
              <small class="muted">{row.cat}{row.id ? ` · 标记 #${row.id}` : ''}</small>
            </>,
          },
          {
            key: 'reason', label: '保护来源',
            render: row => <span class="chip watching">{pinReasons[row.reason] || row.reason}</span>,
          },
          { key: 'date', label: '登记时间', render: row => date(row.pinned_at) },
          {
            key: 'actions', label: '操作',
            render: row => <button class="button button-danger" disabled={busy}
              onClick={() => void unpin(row)}>取消标记</button>,
          },
        ]}
      />
    </section>

    <section id="lifecycleBans" class="section">
      <h2>坏源黑名单</h2>
      <p class="muted">拉黑影响后续候选选择，不会自动删除已存文件。</p>
      <DialogDisclosure id="banEditor" title="拉黑坏源分享" label="拉黑分享">
        <p class="muted">只影响后续候选选择，不会自动删除已存文件。</p>
        <LocalNotice id="banEditorMessage" value={banNotice} />
        <form id="banForm" class="toolbar" onSubmit={event => {
          event.preventDefault();
          ban();
        }}>
          <label class="field">夸克分享链接
            <input id="banUrl" type="url" required value={url} onInput={event => setUrl(event.currentTarget.value)} />
          </label>
          <button disabled={busy}>拉黑此分享</button>
        </form>
      </DialogDisclosure>
      <ResponsiveTable<Ban>
        id="banRows" rows={data.bans} rowKey={row => row.source_url}
        empty="黑名单为空。"
        columns={[
          { key: 'url', label: '分享', render: shareLabel },
          { key: 'reason', label: '原因', render: row => row.reason || '未记录' },
          { key: 'expiry', label: '失效时间', render: row => date(row.expires_at) },
          {
            key: 'actions', label: '操作',
            render: row => <button disabled={busy} onClick={() => void unban(row)}>解除拉黑</button>,
          },
        ]}
      />
    </section>
  </div>;
}
