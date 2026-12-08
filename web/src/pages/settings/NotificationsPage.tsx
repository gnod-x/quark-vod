import { useEffect, useRef, useState } from 'preact/hooks';
import { useDirty, usePageScope } from '../../core/hooks';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { LocalNotice, PageHeading, errorMessage, isAbort, type NoticeState } from './pageSupport';
interface NotificationConfig {
  revision: number;
  source: 'server' | 'defaults' | string;
  viewing_enabled: boolean;
  telegram: {
    enabled: boolean;
    chat_id: string;
    configured: boolean;
    token_configured: boolean
  }
}
interface Draft {
  enabled: boolean;
  viewing: boolean;
  chat: string;
  token: string;
  clear: boolean
}
interface TelegramInput {
  enabled: boolean;
  chat_id: string;
  bot_token?: string;
  clear_token?: true
}
const empty: Draft = {
  enabled: false,
  viewing: false,
  chat: '',
  token: '',
  clear: false
};
function fromConfig(data: NotificationConfig): Draft {
  return {
    enabled: data.telegram.enabled,
    viewing: data.viewing_enabled,
    chat: data.telegram.chat_id || '',
    token: '',
    clear: false
  };
}
export function validateNotification(draft: Draft,
  hasToken: boolean): {
  field: string;
  message: string
}
| null {
  const token = draft.token.trim(),
  chat = draft.chat.trim();
  if (draft.clear && (token || draft.enabled)) return {
    field: token ? 'notificationToken' : 'notificationEnabled',
    message: '清除 token 前请关闭 Telegram，并清空新 token 输入框。'
  };
  if (token && !/^[0-9]{5,20}:[A-Za-z0-9_-]{20,200}$/.test(token)) return {
    field: 'notificationToken',
    message: 'Bot token 格式应为数字 ID、冒号和密钥，请核对 BotFather 提供的完整值。'
  };
  if ((chat && !/^-?[1-9][0-9]{0,19}$/.test(chat)) || (draft.enabled && !chat)) return {
    field: 'notificationChat',
    message: '请填写 1～20 位非零开头的数字 chat ID，可带负号，不能填写 0 或前导零。'
  };
  if (draft.enabled && !token && !hasToken) return {
    field: 'notificationToken',
    message: '启用 Telegram 前请填写 BotFather 提供的 token。'
  };
  return null;
}
export default function NotificationsPage() {
  const { request } = usePageScope();
  const [config, setConfig] = useState<NotificationConfig | null>(null);
  const [draft, setDraft] = useState<Draft>(empty);
  const [baseline, setBaseline] = useState('');
  const [busy, setBusy] = useState(false);
  const [invalid, setInvalid] = useState('');
  const [credentialsOpen, setCredentialsOpen] = useState(false);
  const [notice, setNotice] = useState<NoticeState>({
      text: '正在读取通知配置。'
    });
  const fields = useRef<HTMLFieldSetElement>(null);
  const dirty = Boolean(config) && JSON.stringify(draft) !== baseline;
  useDirty('notifications',
    dirty);
  function update<K extends keyof Draft>(key: K,
    value: Draft[K]) {
    setDraft(current => ({
          ...current,
          [key]: value
        }));
    setInvalid('');
  }
  function apply(data: NotificationConfig) {
    const next = fromConfig(data);
    setConfig(data);
    setDraft(next);
    setBaseline(JSON.stringify(next));
    setInvalid('');
  }
  async function load(force = false) {
    if (busy) return;
    if (force && dirty && !await confirmDialog({
          title: '重新读取通知配置？',
          body: '重新读取会放弃此页尚未保存的通知开关、chat ID 和新 token 输入。已有 token 仍保持只写，不会回显。',
          details: [{
              label: '当前版本',
              value: String(config?.revision ?? '尚未读取')
            }
          ],
          confirmText: '放弃输入并重新读取',
          tone: 'normal'
        })) return;
    setBusy(true);
    try {
      apply(await request<NotificationConfig>('/api/admin/notifications',
          {
            sequenceKey: 'notifications'
          }));
      setNotice({
          text: '通知配置已读取。'
        });
    }
    catch (error) {
      if (!isAbort(error)) setNotice({
          text: `${errorMessage(error)}${dirty ? ' 当前输入已保留。' : ''}`,
          tone: 'error'
        });
    }
    finally {
      setBusy(false);
    }
  }
  async function save(event: Event) {
    event.preventDefault();
    if (!config || busy) return;
    const validation = validateNotification(draft,
      config.telegram.token_configured);
    if (validation) {
      setInvalid(validation.field);
      setNotice({
          text: validation.message,
          tone: 'error'
        });
      const field = fields.current?.querySelector<HTMLElement>(`#${validation.field}`);
      if (!field?.closest('#notificationCredentialsDialog')) setCredentialsOpen(false);
      requestAnimationFrame(() => { if (field?.isConnected) field.focus(); });
      return;
    }
    const telegram: TelegramInput = {
      enabled: draft.enabled,
      chat_id: draft.chat.trim(),
      ...(draft.token.trim() ? {
          bot_token: draft.token.trim()
        }
        : {
        }),
      ...(draft.clear ? {
          clear_token: true as const
        }
        : {
        })
    };
    if (draft.clear && !await confirmDialog({
          title: '清除已保存的 Telegram Bot token？',
          body: '保存后，服务端将移除当前 Bot token，Telegram 通知保持关闭。需要重新填写 token 并启用后才能恢复发送。',
          details: [{
              label: '接收方',
              value: draft.chat.trim() || '未设置 chat ID'
            },
            {
              label: '设置版本',
              value: String(config.revision)
            }
          ],
          confirmText: '清除 token 并保存',
          tone: 'danger'
        })) return;
    setBusy(true);
    setNotice({
        text: '正在保存通知设置。'
      });
    try {
      apply(await request<NotificationConfig>('/api/admin/notifications',
          {
            method: 'PUT',
            body: JSON.stringify({
                revision: config.revision,
                viewing_enabled: draft.viewing,
                telegram
              }),
            sequenceKey: 'notifications-save'
          }));
      setNotice({
          text: '通知设置已保存；新 token 输入已清空。',
          tone: 'success'
        });
      notify('通知设置已保存。',
        'success');
    }
    catch (error) {
      if (!isAbort(error)) setNotice({
          text: `${errorMessage(error)} 当前输入已保留；版本冲突请先复制需保留内容，重新读取后人工合并。`,
          tone: 'error'
        });
    }
    finally {
      setBusy(false);
    }
  }
  const testDisabled = busy || !config || dirty || config.source !== 'server' || !config.telegram.enabled || !config.telegram.configured;
  async function test() {
    if (testDisabled || !config) return;
    setBusy(true);
    try {
      await request<unknown>('/api/admin/notifications/test',
        {
          method: 'POST',
          body: JSON.stringify({
              revision: config.revision
            }),
          sequenceKey: 'notifications-test'
        });
      setNotice({
          text: 'Telegram 已接受测试消息，请在接收端确认。',
          tone: 'success'
        });
    }
    catch (error) {
      if (!isAbort(error)) setNotice({
          text: errorMessage(error),
          tone: 'error'
        });
    }
    finally {
      setBusy(false);
    }
  }
  useEffect(() => {
      void load();
    },
    []);
  return <div class="stack settings-page notifications-page">
  <PageHeading title="通知接收与发送" actions={
    <button id="reloadNotifications" disabled={
      busy
    }
    onClick={
      () => void load(true)
    }
    >重新读取</button>
  }
  >
  <span id="notificationState">{
    config ? `${config.source === 'server' ? '使用已保存配置' : '使用环境默认配置，保存后可发送测试'} · Telegram ${config.telegram.enabled ? '已启用' : '已关闭'} · ${config.telegram.token_configured ? '已配置 token' : '未配置 token'} · 版本 ${config.revision}` : '尚未读取通知配置。'
  }
  </span>
  </PageHeading>
  <form id="notificationForm" onSubmit={
    save
  }
  aria-busy={
    busy
  }
  class="stack">
  <LocalNotice id="notificationMessage" value={
    notice
  }
  />
  <fieldset ref={
    fields
  }
  id="notificationFields" disabled={
    !config
  }
  class="stack">
  <fieldset class="plain-fieldset section settings-section flat-section" disabled={busy}>
  <div class="settings-intro"><h2>发送与提醒</h2><p>决定发送通道及需要接收的事件。</p></div>
  <div class="stack">
  <label class="check">
  <input id="notificationEnabled" type="checkbox" checked={
    draft.enabled
  }
  aria-invalid={
    invalid === 'notificationEnabled' || undefined
  }
  onChange={
    event => update('enabled',
      event.currentTarget.checked)
  }
  />启用 Telegram 通知</label>
  <p class="muted">接收服务运行通知；不会自动启用点播心愿接收机器人。</p>
  <label class="check">
  <input id="notificationViewing" type="checkbox" checked={
    draft.viewing
  }
  onChange={
    event => update('viewing',
      event.currentTarget.checked)
  }
  />接收观看提醒</label>
  <p class="muted">新片上架、升级等观看提醒；发送通道按各自启用设置生效。</p>
  </div></fieldset>
  <section class="section settings-section flat-section">
  <div class="settings-intro"><h2>Telegram 接收配置</h2><p>密钥只写入服务端。已有 token 不会回填。</p></div>
  <fieldset class="plain-fieldset form-grid" disabled={busy}>
  <label class="field">Bot token<input id="notificationToken" type="password" maxLength={
    222
  }
  autoComplete="new-password" spellcheck={
    false
  }
  autoCapitalize="none" value={
    draft.token
  }
  onInput={
    event => update('token',
      event.currentTarget.value)
  }
  aria-invalid={
    invalid === 'notificationToken' || undefined
  }
  aria-describedby="notificationTokenHelp notificationMessage" />
  <small id="notificationTokenHelp">留空保留已有 token；填写新值可替换。保存后清空输入，已有 token 不回显。</small>
  </label>
  <label class="field">接收方 chat ID<input id="notificationChat" maxLength={
    21
  }
  autoComplete="off" spellcheck={
    false
  }
  value={
    draft.chat
  }
  onInput={
    event => update('chat',
      event.currentTarget.value)
  }
  aria-invalid={
    invalid === 'notificationChat' || undefined
  }
  aria-describedby="notificationChatHelp notificationMessage" />
  <small id="notificationChatHelp">填写有符号数字 ID；个人通常为正数，群组通常以 -100 开头。</small>
  </label>
  </fieldset>
  <DialogDisclosure id="notificationCredentials" className="notification-danger" title="移除通知凭据" disabled={busy}
    open={credentialsOpen} onOpenChange={setCredentialsOpen}>
  <label class="check">
  <input id="notificationClear" type="checkbox" checked={
    draft.clear
  }
  onChange={
    event => update('clear',
      event.currentTarget.checked)
  }
  aria-describedby="notificationClearHelp" />清除已保存的 Bot token</label>
  <p id="notificationClearHelp" class="muted">清除前请关闭 Telegram，且不要同时填写新 token。保存时生效。</p>
  <LocalNotice id="notificationCredentialsMessage" value={notice} />
  <button type="submit" class="button-danger" disabled={!dirty || busy}>保存通知设置</button>
  </DialogDisclosure></section>
  <div class="toolbar save-bar">
  <button id="saveNotifications" class="button button-primary" type="submit" disabled={
    !dirty || busy
  }
  >保存通知设置</button>
  <button id="testNotifications" type="button" disabled={
    testDisabled
  }
  onClick={
    () => void test()
  }
  >发送测试</button>
  <span id="notificationDirty" class={dirty ? 'dirty-indicator' : 'muted'} aria-live="polite">{
    dirty ? '有未保存的修改；请先保存。' : ''
  }
  </span>
  </div>
  <p id="notificationTestHelp" class="muted">测试使用已保存配置；修改后请先保存。限流时请按提示等待，不要连续发送。</p>
  </fieldset>
  </form>
  <DialogDisclosure id="notificationGuide" className="section notification-guide" title="首次连接 Telegram · 设置指南">
  <ol>
  <li>在 Telegram 打开官方 <a href="https://t.me/BotFather" target="_blank" rel="noopener noreferrer">@BotFather</a>，发送 /newbot 创建机器人，复制它提供的 token。</li>
  <li>打开自己的机器人并发送 /start；群组接收则先把机器人加入群组并发送一条消息。</li>
  <li>个人 chat ID 可通过 @userinfobot 查询；群组可通过 @RawDataBot 查看消息中的 chat.id，取得后可将查询机器人移出群组。不要向这些机器人提供 Bot token。</li>
  <li>填写 token 和 chat ID，启用并保存，再发送测试；在接收端确认消息。</li>
  </ol>
  </DialogDisclosure>
  </div>;
}
