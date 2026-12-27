import { useEffect, useRef, useState } from 'preact/hooks';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { useDirty, usePageScope } from '../../core/hooks';
import { confirmDialog } from '../../state/dialog';
import { dirtyTabs } from '../../state/dirty';
import { notify } from '../../state/feedback';
import { LocalNotice, PageHeading, errorMessage, isAbort, type NoticeState } from './pageSupport';
import { RuntimeSetupSection } from './RuntimeSetupSection';
import { DriveSettingsSection } from './DriveSettingsSection';
const linkFields = [
  ['jellyfin_href',
    'Jellyfin 播放入口'],
  ['cinema_href',
    '影院入口'],
  ['iptv_href',
    '直播入口'],
  ['danmaku_href',
    '弹幕入口'],
] as const;
type LinkKey = typeof linkFields[number][0];
interface ConfigurationInput {
  rss_url: string;
  douban_feeds: string[];
  telegram_allowed_chat_ids: string[];
  wecom_corp_id: string;
  integrations: Record<LinkKey,
  string>;
}
interface ConfigurationResponse extends ConfigurationInput {
  revision: number;
  secrets?: {
    ai_configured?: boolean;
    jellyfin_configured?: boolean;
    telegram_configured?: boolean;
    wecom_configured?: boolean
  };
}
interface Draft {
  rss_url: string;
  douban_feeds: string;
  telegram_allowed_chat_ids: string;
  wecom_corp_id: string;
  jellyfin_href: string;
  cinema_href: string;
  iptv_href: string;
  danmaku_href: string
}
const blank: Draft = {
  rss_url: '',
  douban_feeds: '',
  telegram_allowed_chat_ids: '',
  wecom_corp_id: '',
  jellyfin_href: '',
  cinema_href: '',
  iptv_href: '',
  danmaku_href: ''
};
const lines = (value: string) => value.split('\n').map(item => item.trim()).filter(Boolean);
const input = (draft: Draft): ConfigurationInput => ({
    rss_url: draft.rss_url.trim(),
    douban_feeds: lines(draft.douban_feeds),
    telegram_allowed_chat_ids: lines(draft.telegram_allowed_chat_ids),
    wecom_corp_id: draft.wecom_corp_id.trim(),
    integrations: {
      jellyfin_href: draft.jellyfin_href.trim(),
      cinema_href: draft.cinema_href.trim(),
      iptv_href: draft.iptv_href.trim(),
      danmaku_href: draft.danmaku_href.trim()
    }
  });
export default function ConfigurationPage() {
  const { request } = usePageScope();
  const [config, setConfig] = useState<ConfigurationResponse | null>(null);
  const [draft, setDraft] = useState<Draft>(blank);
  const [baseline, setBaseline] = useState('');
  const [runtimeDirty, setRuntimeDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const operation = useRef(false);
  const [activeDialog, setActiveDialog] = useState('');
  const [notice, setNotice] = useState<NoticeState>({
      text: '正在读取集成设置…'
    });
  const [saveNotice, setSaveNotice] = useState<NoticeState>({ text: '' });
  const dirty = Boolean(config) && JSON.stringify(input(draft)) !== baseline;
  useDirty('configuration',
    dirty || runtimeDirty);
  function update(key: keyof Draft,
    value: string) {
    setDraft(current => ({
          ...current,
          [key]: value
        }));
  }
  async function load(force = false) {
    if (operation.current) return;
    operation.current = true;
    setBusy(true);
    try {
      if (force && dirty && !await confirmDialog({
          title: '重新读取集成设置？',
          body: '服务器设置将替换这页尚未保存的订阅与入口输入。请先复制需要合并的内容。',
          details: [{
              label: '当前版本',
              value: String(config?.revision ?? '尚未读取')
            }
          ],
          confirmText: '放弃输入并重新读取',
          tone: 'normal'
        })) return;
      const data = await request<ConfigurationResponse>('/api/admin/workbench/settings',
        {
          sequenceKey: 'configuration'
        });
      const next: Draft = {
        rss_url: data.rss_url || '',
        douban_feeds: (data.douban_feeds || []).join('\n'),
        telegram_allowed_chat_ids: (data.telegram_allowed_chat_ids || []).join('\n'),
        wecom_corp_id: data.wecom_corp_id || '',
        jellyfin_href: data.integrations?.jellyfin_href || '',
        cinema_href: data.integrations?.cinema_href || '',
        iptv_href: data.integrations?.iptv_href || '',
        danmaku_href: data.integrations?.danmaku_href || ''
      };
      setConfig(data);
      setDraft(next);
      setBaseline(JSON.stringify(input(next)));
      setSaveNotice({ text: '' });
      setNotice({
          text: `已读取版本 ${data.revision}。修改在保存后的下一次任务启动时生效。`
        });
    }
    catch (error) {
      if (!isAbort(error)) setNotice({
          text: `${errorMessage(error)}${dirty ? ' 当前输入已保留。' : ''}`,
          tone: 'error'
        });
    }
    finally {
      operation.current = false;
      setBusy(false);
    }
  }
  async function save(event: Event) {
    event.preventDefault();
    if (!config || operation.current) return;
    operation.current = true;
    setBusy(true);
    const body = {
      revision: config.revision,
      ...input(draft)
    };
    try {
      const data = await request<Partial<ConfigurationResponse> & {
        revision: number
      }
      >('/api/admin/workbench/settings',
        {
          method: 'PUT',
          body: JSON.stringify(body),
          sequenceKey: 'configuration-save'
        });
      setConfig({
          ...config,
          ...body,
          ...data
        });
      setBaseline(JSON.stringify(input(draft)));
      const result: NoticeState = {
          text: `集成设置已保存 · 版本 ${data.revision}。未触发任务，也未启用计划。`,
          tone: 'success'
        };
      setNotice(result);
      setSaveNotice(result);
      notify('集成设置已保存。',
        'success');
    }
    catch (error) {
      if (!isAbort(error)) {
        const result: NoticeState = {
          text: `${errorMessage(error)} 当前输入已保留；版本冲突时请先复制需保留内容，重新读取后人工合并。`,
          tone: 'error'
        };
        setNotice(result);
        setSaveNotice(result);
      }
    }
    finally {
      operation.current = false;
      setBusy(false);
    }
  }
  function jumpTo(id: string) {
    const target = document.getElementById(id);
    if (!target) return;
    if (target instanceof HTMLDetailsElement) {
      target.open = true;
      target.querySelector<HTMLElement>('summary')?.focus({ preventScroll: true });
    } else target.focus({ preventScroll: true });
    target.scrollIntoView({ block: 'start', behavior: 'instant' });
  }
  useEffect(() => {
      void load();
    },
    []);
  return <div class="stack settings-page configuration-page">
  <PageHeading title="配置与集成">完成基础连接，再接入需要的网盘。各分节独立保存。</PageHeading>
  <nav class="configuration-jumps" aria-label="配置分节">
    <button type="button" onClick={() => jumpTo('configurationRuntime')}>基础连接</button>
    <button type="button" onClick={() => jumpTo('driveAccounts')}>网盘接入</button>
    <button type="button" onClick={() => jumpTo('configurationIntegrations')}>订阅与入口</button>
    <button type="button" onClick={() => jumpTo('drivePluginMaintenance')}>驱动维护 · 高级</button>
  </nav>
  {dirtyTabs.value.includes('configuration') && <div class="dirty-banner" role="status">本页有未保存的输入或待核对的操作。请在对应分节处理后离开。</div>}
  <section id="configurationRuntime" class="configuration-section" tabIndex={-1} aria-label="基础连接">
    <RuntimeSetupSection onDirtyChange={setRuntimeDirty} activeDialog={activeDialog}
      onActiveDialogChange={setActiveDialog} />
  </section>
  <DriveSettingsSection />
  <section id="configurationIntegrations" class="stack integration-settings configuration-section" tabIndex={-1} aria-label="订阅与服务入口">
  <div class="section-head"><div><h2>订阅与服务入口</h2><p>订阅偏好和播放入口独立于基础连接保存。</p></div>
    <button id="configurationReload" type="button" disabled={busy} onClick={() => void load(true)}>重新读取订阅设置</button>
  </div>
  <LocalNotice id="configurationMessage" value={
    notice
  }
  />
  <form id="configurationForm" onSubmit={
    save
  }
  aria-busy={
    busy
  }
  >
  <fieldset id="configurationFields" disabled={
    !config
  }
  class="stack">
  <DialogDisclosure id="integrationSubscriptions" className="section settings-section flat-section" title="订阅与接收范围" disabled={busy}
    open={activeDialog === 'subscriptions'} onOpenChange={value => setActiveDialog(value ? 'subscriptions' : '')}
    label={<span class="setting-entry"><strong>订阅与接收范围</strong>
      <small>{draft.rss_url ? 'RSS 已配置' : 'RSS 未配置'} · {lines(draft.douban_feeds).length} 条豆瓣订阅 · {lines(draft.telegram_allowed_chat_ids).length} 个白名单账号</small>
    </span>}>
  <p class="muted">推荐来源与允许接收消息的账号。</p>
  <div class="form-grid">
  <label class="field">推荐 RSS 地址<input id="config-rss_url" type="url" value={
    draft.rss_url
  }
  onInput={
    event => update('rss_url',
      event.currentTarget.value)
  }
  />
  </label>
  <label class="field">企业微信 Corp ID<input id="config-wecom_corp_id" value={
    draft.wecom_corp_id
  }
  onInput={
    event => update('wecom_corp_id',
      event.currentTarget.value)
  }
  />
  </label>
  <label class="field">豆瓣订阅地址（每行一条）<textarea id="config-douban_feeds" rows={
    4
  }
  value={
    draft.douban_feeds
  }
  onInput={
    event => update('douban_feeds',
      event.currentTarget.value)
  }
  />
  </label>
  <label class="field">Telegram 接收白名单（每行一个 chat ID）<textarea id="config-telegram_allowed_chat_ids" rows={
    4
  }
  value={
    draft.telegram_allowed_chat_ids
  }
  onInput={
    event => update('telegram_allowed_chat_ids',
      event.currentTarget.value)
  }
  />
  </label>
  </div>
  <LocalNotice id="integrationSubscriptionsMessage" value={saveNotice} />
  <button type="submit" class="button-primary" disabled={!dirty || busy}>保存集成设置</button>
  </DialogDisclosure>
  <DialogDisclosure id="integrationLinks" className="section settings-section flat-section" title="服务入口" disabled={busy}
    open={activeDialog === 'links'} onOpenChange={value => setActiveDialog(value ? 'links' : '')}
    label={<span class="setting-entry"><strong>服务入口</strong>
      <small>已配置 {linkFields.filter(([key]) => draft[key].trim()).length} / {linkFields.length} 个入口</small>
    </span>}>
  <p class="muted">为影院、直播与播放器提供明确的跳转入口。</p>
  <div class="form-grid">{
    linkFields.map(([key,
          label]) => <label class="field" key={
        key
      }
      >{
        label
      }
      <input id={
        `config-${key}`
      }
      value={
        draft[key]
      }
      onInput={
        event => update(key,
          event.currentTarget.value)
      }
      placeholder="同源相对路径或 HTTPS 地址" />
      </label>)
  }
  </div>
  <LocalNotice id="integrationLinksMessage" value={saveNotice} />
  <button type="submit" class="button-primary" disabled={!dirty || busy}>保存集成设置</button>
  </DialogDisclosure>
  <p id="configurationSecrets" class="muted">{
    config && Object.entries({
        AI: config.secrets?.ai_configured,
        Jellyfin: config.secrets?.jellyfin_configured,
        Telegram: config.secrets?.telegram_configured,
        企业微信: config.secrets?.wecom_configured
      }).map(([name,
          enabled]) => `${name}：${enabled ? '已配置' : '未配置'}`).join(' · ')
  }
  </p>
  <div class="toolbar save-bar">
  <button type="submit" class="button button-primary" disabled={
    !dirty || busy
  }
  >保存集成设置</button>
  <span class={dirty ? 'dirty-indicator' : 'muted'} role="status">{
    dirty ? '有未保存的修改。' : '当前输入与已读取版本一致。'
  }
  </span>
  </div>
  </fieldset>
  </form>
  <aside class="inset configuration-accounts-note" aria-label="账号凭据说明">
    <div>
      <strong>账号凭据单独维护</strong>
      <p class="quiet">夸克及其他网盘的授权、目录和只读检测位于网盘账号。</p>
    </div>
    <button type="button" class="button button-primary" onClick={() => jumpTo('driveAccounts')}>管理网盘账号</button>
  </aside>
  </section>
  </div>;
}
