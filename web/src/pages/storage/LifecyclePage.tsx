import { useEffect, useState } from 'preact/hooks';
import { usePageScope } from '../../core/hooks';
import { ResponsiveTable } from '../../components/ResponsiveTable';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import { LocalNotice, PageHeading, date, errorMessage, isAbort, type NoticeState } from '../settings/pageSupport';
interface Expiry {
  id: number;
  transfer_id: number;
  title: string;
  cat: string;
  due_at: number
}
interface Pin {
  cat: string;
  title: string;
  reason: string;
  pinned_at: number
}
interface Ban {
  source_url: string;
  reason: string;
  expires_at: number
}
interface LifecycleData {
  queue: Expiry[];
  pins: Pin[];
  bans: Ban[]
}
type LifecycleAction = {
  action: 'extend';
  id: number
}
| {
  action: 'pin' | 'unpin';
  cat: string;
  title: string
}
| {
  action: 'ban' | 'unban';
  source_url: string
};
const reasons: Record<string,
string> = {
  manual: '手动置顶',
  favorited: '收藏',
  manual_add: '手动入库',
  preheated: '自动预热',
  played: '观看标记'
};
function remaining(timestamp: number) {
  const hours = Math.ceil((timestamp * 1000 - Date.now()) / 3600000);
  return hours <= 0 ? '已到期，待保护核查' : hours < 24 ? `${hours} 小时` : `${Math.ceil(hours / 24)} 天`;
}
export default function LifecyclePage() {
  const { request } = usePageScope();
  const [data, setData] = useState<LifecycleData>({
      queue: [],
      pins: [],
      bans: []
    });
  const [busy, setBusy] = useState(false);
  const [pinNotice, setPinNotice] = useState<NoticeState>({ text: '' });
  const [banNotice, setBanNotice] = useState<NoticeState>({ text: '' });
  function feedback(action: LifecycleAction['action'], value: NoticeState) {
    setNotice(value);
    if (action === 'pin') setPinNotice(value);
    if (action === 'ban') setBanNotice(value);
  }
  const [notice, setNotice] = useState<NoticeState>({
      text: ''
    });
  const [category, setCategory] = useState('');
  const [title, setTitle] = useState('');
  const [url, setUrl] = useState('');
  async function load() {
    try {
      setData(await request<LifecycleData>('/api/admin/lifecycle',
          {
            sequenceKey: 'lifecycle'
          }));
    }
    catch (error) {
      if (!isAbort(error)) setNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
  }
  async function mutate(body: LifecycleAction,
    message: string) {
    if (busy) return;
    setBusy(true);
    try {
      await request<{
        ok: boolean
      }
      >('/api/admin/lifecycle',
        {
          method: 'POST',
          body: JSON.stringify(body),
          sequenceKey: 'lifecycle-mutation'
        });
      await load();
      feedback(body.action, {
          text: message,
          tone: 'success'
        });
      notify(message,
        'success');
      if (body.action === 'pin') setTitle('');
      if (body.action === 'ban') setUrl('');
    }
    catch (error) {
      if (!isAbort(error)) feedback(body.action, {
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      setBusy(false);
    }
  }
  async function unpin(item: Pin) {
    if (await confirmDialog({
          title: `取消《${item.title}》的保护标记？`,
          body: '取消后，此作品可能进入正常到期与配额清理；此操作不会立即删除文件。请确认不再需要这条保护。',
          details: [{
              label: '作品',
              value: item.title
            },
            {
              label: '分类',
              value: item.cat
            },
            {
              label: '保护来源',
              value: reasons[item.reason] || item.reason
            }
          ],
          confirmText: '取消此作品保护',
          tone: 'danger'
        })) await mutate({
        action: 'unpin',
        cat: item.cat,
        title: item.title
      },
      '作品保护标记已取消。');
  }
  async function unban(item: Ban) {
    if (await confirmDialog({
          title: '解除这个分享的拉黑？',
          body: '解除后，该分享可重新进入后续搜源候选。请确认原有身份、播放或广告问题已经核实。',
          details: [{
              label: '分享',
              value: item.source_url.replace(/[?#].*$/,
                '')
            },
            {
              label: '原原因',
              value: item.reason || '未记录'
            }
          ],
          confirmText: '解除此分享拉黑',
          tone: 'danger'
        })) await mutate({
        action: 'unban',
        source_url: item.source_url
      },
      '该分享已从黑名单移除。');
  }
  function jumpToSection(id: string) {
    const target = document.getElementById(id);
    const anchors = document.getElementById('lifecycleAnchors');
    if (!target || !anchors) return;
    const stickyTop = Number.parseFloat(getComputedStyle(anchors).top) || 0;
    const top = window.scrollY + target.getBoundingClientRect().top - stickyTop - anchors.offsetHeight - 12;
    window.scrollTo({ top: Math.max(0, top), behavior: 'instant' });
  }
  useEffect(() => {
      void load();
    },
    []);
  return <div class="stack lifecycle-page">
  <PageHeading title="到期与保护" actions={
    <button id="refreshLifecycle" disabled={
      busy
    }
    onClick={
      () => void load()
    }
    >刷新保护状态</button>
  }
  >查看到期队列、作品保护与坏源黑名单。所有清理仍受播放与保护核验约束。</PageHeading>
  <LocalNotice id="lifecycleMessage" value={
    notice
  }
  />
  <dl class="metrics-strip metrics-grid" aria-label="到期与保护摘要">
    <div><dt>到期队列</dt><dd>{data.queue.length}</dd></div>
    <div><dt>已到期待核查</dt><dd>{data.queue.filter(item => item.due_at * 1000 <= Date.now()).length}</dd></div>
    <div><dt>保护作品</dt><dd>{data.pins.length}</dd></div>
    <div><dt>黑名单</dt><dd>{data.bans.length}</dd></div>
  </dl>
  <nav id="lifecycleAnchors" class="lifecycle-anchor-nav" aria-label="到期与保护分区">
    <button type="button" onClick={() => jumpToSection('lifecycleExpiry')}>到期队列</button>
    <button type="button" onClick={() => jumpToSection('lifecyclePins')}>作品保护</button>
    <button type="button" onClick={() => jumpToSection('lifecycleBans')}>坏源黑名单</button>
  </nav>
  <section id="lifecycleExpiry" class="section">
<div class="section-head"><div><h2>到期队列</h2><p>到期后仍需核查观看、收藏与写入保护。</p></div></div>
  <ResponsiveTable<Expiry> id="expiryRows" rows={
    data.queue
  }
  rowKey={
    row => String(row.id)
  }
  empty="目前没有待到期清理任务。" columns={
    [
      {
        key: 'work',
        label: '作品',
        render: row => <>
        <strong>{
          row.title
        }
        </strong>
        <small class="muted">{
          row.cat
        }
        · 任务 #{
          row.transfer_id
        }
        · 到期项 #{
          row.id
        }
        </small>
        </>
      },
      {
        key: 'date',
        label: '计划到期',
        render: row => date(row.due_at)
      },
      {
        key: 'remaining',
        label: '剩余时间',
        render: row => <span class={'chip ' + (row.due_at * 1000 <= Date.now() ? 'warning' : 'pending')}>{remaining(row.due_at)}</span>
      },
      {
        key: 'actions',
        label: '操作',
        render: row => <button disabled={
          busy
        }
        onClick={
          () => void mutate({
              action: 'extend',
              id: row.id
            },
            `《${row.title}》的到期时间已延期 7 天。`)
        }
        >延期 7 天</button>
      },
    ]
  }
  />
  </section>
  <section id="lifecyclePins" class="section">
<div class="section-head"><div><h2>作品保护</h2><p>以分类和准确片名登记保护。</p></div><span class="chip watching">{data.pins.length} 部受保护</span></div>
  <DialogDisclosure id="pinEditor" title="新增作品保护" label="保护作品">
  <p class="muted">按分类和准确片名登记保护；关闭后保留本页输入。</p>
  <LocalNotice id="pinEditorMessage" value={pinNotice} />
  <form id="pinForm" class="toolbar" onSubmit={
    event => {
      event.preventDefault();
      void mutate({
          action: 'pin',
          cat: category.trim(),
          title: title.trim()
        },
        '作品已手动置顶。');
    }
  }
  >
  <label class="field">分类<input id="pinCategory" required value={
    category
  }
  onInput={
    event => setCategory(event.currentTarget.value)
  }
  placeholder="如 国产剧集" />
  </label>
  <label class="field">准确片名<input id="pinTitle" required value={
    title
  }
  onInput={
    event => setTitle(event.currentTarget.value)
  }
  />
  </label>
  <button class="button-secondary" disabled={
    busy
  }
  >保护此作品</button>
  </form>
  </DialogDisclosure>
  <ResponsiveTable<Pin> id="pinRows" rows={
    data.pins
  }
  rowKey={
    row => `${row.cat}-${row.title}`
  }
  empty="尚无保护标记。可按分类和准确片名手动置顶。" columns={
    [
      {
        key: 'work',
        label: '作品',
        render: row => <>
        <strong>{
          row.title
        }
        </strong>
        <small class="muted">{
          row.cat
        }
        </small>
        </>
      },
      {
        key: 'reason',
        label: '保护来源',
        render: row => <span class="chip watching">{reasons[row.reason] || row.reason}</span>
      },
      {
        key: 'date',
        label: '登记时间',
        render: row => date(row.pinned_at)
      },
      {
        key: 'actions',
        label: '操作',
        render: row => <button class="button button-danger" disabled={
          busy
        }
        onClick={
          () => void unpin(row)
        }
        >取消标记</button>
      },
    ]
  }
  />
  </section>
  <section id="lifecycleBans" class="section">
  <h2>坏源黑名单</h2>
  <p class="muted">拉黑影响后续候选选择，不会自动删除已存文件。</p>
  <DialogDisclosure id="banEditor" title="拉黑坏源分享" label="拉黑分享">
  <p class="muted">只影响后续候选选择，不会自动删除已存文件。</p>
  <LocalNotice id="banEditorMessage" value={banNotice} />
  <form id="banForm" class="toolbar" onSubmit={
    event => {
      event.preventDefault();
      if (!/^https:\/\/pan\.quark\.cn\/s\/[A-Za-z0-9]+(?:[/?#]|$)/.test(url.trim())) {
    feedback('ban', {
        text: '请填写有效的夸克分享链接。',
        tone: 'error'
      });
    return;
  }
  void mutate({
      action: 'ban',
      source_url: url.trim()
    },
    '该分享已拉黑。');
}
}
>
<label class="field">夸克分享链接<input id="banUrl" type="url" required value={
  url
}
onInput={
  event => setUrl(event.currentTarget.value)
}
/>
</label>
<button disabled={
  busy
}
>拉黑此分享</button>
</form>
</DialogDisclosure>
<ResponsiveTable<Ban> id="banRows" rows={
  data.bans
}
rowKey={
  row => row.source_url
}
empty="黑名单为空。" columns={
  [
    {
      key: 'url',
      label: '分享',
      render: row => row.source_url.replace(/[?#].*$/,
        '')
    },
    {
      key: 'reason',
      label: '原因',
      render: row => row.reason || '未记录'
    },
    {
      key: 'expiry',
      label: '失效时间',
      render: row => date(row.expires_at)
    },
    {
      key: 'actions',
      label: '操作',
      render: row => <button disabled={
        busy
      }
      onClick={
        () => void unban(row)
      }
      >解除拉黑</button>
    },
  ]
}
/>
</section>
</div>;
}
