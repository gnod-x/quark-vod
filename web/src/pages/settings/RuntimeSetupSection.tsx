import { useEffect, useRef, useState } from 'preact/hooks';
import { DialogDisclosure } from '../../components/DialogDisclosure';
import { BusinessDialog } from '../../components/BusinessDialog';
import { usePageScope } from '../../core/hooks';
import { navigate } from '../../state/router';
import { confirmDialog } from '../../state/dialog';
import { notify } from '../../state/feedback';
import { ObiStrip } from '../../components/ObiStrip';
import { LocalNotice, errorMessage, isAbort, type NoticeState } from './pageSupport';

interface RuntimeSecrets {
  openlist_pass_configured: boolean;
  quark_cookie_configured: boolean;
  tmdb_key_configured: boolean;
  jellyfin_key_configured: boolean;
  ai_key_configured?: boolean;
  quark_official_configured?: boolean;
  quark_official_token_source?: string;
}

interface RuntimeReadiness {
  openlist_configured: boolean;
  quark_cookie_configured: boolean;
  search_sources_configured: boolean;
  search_enabled_count: number;
  tmdb_configured: boolean;
  jellyfin_configured: boolean;
  ai_configured?: boolean;
  core_ready: boolean;
}

interface RuntimeSettingsResponse {
  revision: number;
  source: string;
  openlist_api: string;
  openlist_public: string;
  openlist_admin_user: string;
  quark_mount: string;
  quark_play_mount: string;
  quark_vod_root: string;
  quark_play_root: string;
  pending_base_url: string;
  jellyfin_enabled: boolean;
  jellyfin_api_base: string;
  jellyfin_public_url: string;
  ai_enabled?: boolean;
  ai_base_url?: string;
  ai_model?: string;
  secrets: RuntimeSecrets;
  readiness: RuntimeReadiness;
}

interface RuntimeDraft {
  openlist_api: string;
  openlist_public: string;
  openlist_admin_user: string;
  openlist_admin_pass: string;
  clear_openlist_pass: boolean;
  quark_mount: string;
  quark_play_mount: string;
  quark_vod_root: string;
  quark_play_root: string;
  pending_base_url: string;
  tmdb_api_key: string;
  clear_tmdb_api_key: boolean;
  jellyfin_enabled: boolean;
  jellyfin_api_base: string;
  jellyfin_public_url: string;
  jellyfin_api_key: string;
  clear_jellyfin_api_key: boolean;
  ai_enabled: boolean;
  ai_base_url: string;
  ai_model: string;
  ai_api_key: string;
  clear_ai_api_key: boolean;
}

interface TestResult {
  ok: boolean;
  openlist: { ok: boolean; detail: string };
  quark: { ok: boolean; detail: string };
  jellyfin: { enabled: boolean; ok: boolean; detail: string };
  search: { ok: boolean; enabled_count: number; detail: string };
  ai?: { enabled: boolean; ok: boolean; detail: string };
}

interface OfficialOAuthStatus {
  configured: boolean;
  source: string;
  active?: number;
}

const sectionFields: Record<'openlist' | 'mounts' | 'cinema' | 'ai', (keyof RuntimeDraft)[]> = {
  openlist: ['openlist_api', 'openlist_public', 'openlist_admin_user', 'openlist_admin_pass', 'clear_openlist_pass'],
  mounts: ['quark_mount', 'quark_play_mount', 'quark_vod_root', 'quark_play_root', 'pending_base_url'],
  cinema: ['tmdb_api_key', 'clear_tmdb_api_key', 'jellyfin_enabled', 'jellyfin_api_base', 'jellyfin_public_url', 'jellyfin_api_key', 'clear_jellyfin_api_key'],
  ai: ['ai_enabled', 'ai_base_url', 'ai_model', 'ai_api_key', 'clear_ai_api_key'],
};

function loopback(value: string) {
  try {
    const host = new URL(value).hostname;
    return host === 'localhost' || host === '[::1]' || host.startsWith('127.');
  } catch {
    return false;
  }
}

const emptyDraft: RuntimeDraft = {
  openlist_api: '',
  openlist_public: '',
  openlist_admin_user: 'admin',
  openlist_admin_pass: '',
  clear_openlist_pass: false,
  quark_mount: '/夸克网盘',
  quark_play_mount: '/夸克',
  quark_vod_root: '/夸克网盘/点播',
  quark_play_root: '/夸克/点播',
  pending_base_url: '',
  tmdb_api_key: '',
  clear_tmdb_api_key: false,
  jellyfin_enabled: false,
  jellyfin_api_base: '',
  jellyfin_public_url: '',
  jellyfin_api_key: '',
  clear_jellyfin_api_key: false,
  ai_enabled: false,
  ai_base_url: '',
  ai_model: '',
  ai_api_key: '',
  clear_ai_api_key: false,
};

function toDraft(data: RuntimeSettingsResponse): RuntimeDraft {
  return {
    openlist_api: data.openlist_api || '',
    openlist_public: data.openlist_public || '',
    openlist_admin_user: data.openlist_admin_user || 'admin',
    openlist_admin_pass: '',
    clear_openlist_pass: false,
    quark_mount: data.quark_mount || '/夸克网盘',
    quark_play_mount: data.quark_play_mount || '/夸克',
    quark_vod_root: data.quark_vod_root || '',
    quark_play_root: data.quark_play_root || '',
    pending_base_url: data.pending_base_url || '',
    tmdb_api_key: '',
    clear_tmdb_api_key: false,
    jellyfin_enabled: Boolean(data.jellyfin_enabled),
    jellyfin_api_base: data.jellyfin_api_base || '',
    jellyfin_public_url: data.jellyfin_public_url || '',
    jellyfin_api_key: '',
    clear_jellyfin_api_key: false,
    ai_enabled: Boolean(data.ai_enabled),
    ai_base_url: data.ai_base_url || '',
    ai_model: data.ai_model || '',
    ai_api_key: '',
    clear_ai_api_key: false,
  };
}

function serialize(draft: RuntimeDraft) {
  return {
    openlist_api: draft.openlist_api.trim(),
    openlist_public: draft.openlist_public.trim(),
    openlist_admin_user: draft.openlist_admin_user.trim(),
    openlist_admin_pass: draft.openlist_admin_pass.trim(),
    clear_openlist_pass: draft.clear_openlist_pass,
    quark_mount: draft.quark_mount.trim(),
    quark_play_mount: draft.quark_play_mount.trim(),
    quark_vod_root: draft.quark_vod_root.trim(),
    quark_play_root: draft.quark_play_root.trim(),
    pending_base_url: draft.pending_base_url.trim(),
    tmdb_api_key: draft.tmdb_api_key.trim(),
    clear_tmdb_api_key: draft.clear_tmdb_api_key,
    jellyfin_enabled: draft.jellyfin_enabled,
    jellyfin_api_base: draft.jellyfin_api_base.trim(),
    jellyfin_public_url: draft.jellyfin_public_url.trim(),
    jellyfin_api_key: draft.jellyfin_api_key.trim(),
    clear_jellyfin_api_key: draft.clear_jellyfin_api_key,
    ai_enabled: draft.ai_enabled,
    ai_base_url: draft.ai_base_url.trim(),
    ai_model: draft.ai_model.trim(),
    ai_api_key: draft.ai_api_key.trim(),
    clear_ai_api_key: draft.clear_ai_api_key,
  };
}

interface RuntimeSetupProps {
  onDirtyChange?: (dirty: boolean) => void;
  activeDialog?: string;
  onActiveDialogChange?: (id: string) => void;
}

export function RuntimeSetupSection({ onDirtyChange, activeDialog: controlledActiveDialog, onActiveDialogChange }: RuntimeSetupProps) {
  const { request } = usePageScope();
  const [data, setData] = useState<RuntimeSettingsResponse | null>(null);
  const [draft, setDraft] = useState<RuntimeDraft>(emptyDraft);
  const [baseline, setBaseline] = useState('');
  const [busy, setBusy] = useState('');
  const operation = useRef(false);
  const [cookie, setCookie] = useState('');
  const [testResult, setTestResult] = useState<TestResult | null>(null);
  const [testOpen, setTestOpen] = useState(false);
  const [localActiveDialog, setLocalActiveDialog] = useState('');
  const testOrigin = useRef<HTMLElement | null>(null);
  const [testNotice, setTestNotice] = useState<NoticeState>({ text: '' });
  const [testConfig, setTestConfig] = useState<{ revision: number; snapshot: string } | null>(null);
  const [testInvalidated, setTestInvalidated] = useState(false);
  const [noticeIsTest, setNoticeIsTest] = useState(false);
  const [saveNotice, setSaveNotice] = useState<NoticeState>({ text: '' });
  const [cookieNotice, setCookieNotice] = useState<NoticeState>({ text: '' });
  const [oauthNotice, setOauthNotice] = useState<NoticeState>({ text: '' });
  const [notice, setNotice] = useState<NoticeState>({ text: '正在读取基础连接与开箱就绪状态…' });
  const [oauth, setOauth] = useState<OfficialOAuthStatus | null>(null);
  const [oauthBusy, setOauthBusy] = useState(false);
  const [oauthSessionId, setOauthSessionId] = useState('');
  const [oauthAuthorizeUrl, setOauthAuthorizeUrl] = useState('');
  const oauthPopup = useRef<Window | null>(null);
  const oauthSessionIdRef = useRef('');

  const dirty = Boolean(data) && JSON.stringify(serialize(draft)) !== baseline;
  const cookieDirty = Boolean(cookie.trim());
  const staleTest = Boolean(testConfig && (dirty || testInvalidated
    || data?.revision !== testConfig.revision || baseline !== testConfig.snapshot));
  const currentTestNotice: NoticeState = testConfig && staleTest ? {
    text: `上次检测基于基础配置版本 ${testConfig.revision}；${dirty ? '当前有未保存修改，请先保存再重新检测' : '当前配置需重新检测'}。`,
    tone: 'warning',
  } : testConfig ? { ...testNotice, text: `基础配置版本 ${testConfig.revision} · ${testNotice.text}` } : testNotice;
  const activeDialog = controlledActiveDialog ?? localActiveDialog;
  function setActiveDialog(id: string) {
    if (onActiveDialogChange) onActiveDialogChange(id);
    else setLocalActiveDialog(id);
  }

  function feedback(kind: 'save' | 'cookie' | 'oauth', value: NoticeState) {
    setNoticeIsTest(false);
    setNotice(value);
    ({ save: setSaveNotice, cookie: setCookieNotice, oauth: setOauthNotice })[kind](value);
  }

  const dialogState = (id: string) => ({
    open: activeDialog === id,
    onOpenChange: (value: boolean) => { if (value) setTestOpen(false); setActiveDialog(value ? id : ''); },
  });

  useEffect(() => {
    onDirtyChange?.(dirty || cookieDirty);
  }, [dirty, cookieDirty, onDirtyChange]);

  function update<K extends keyof RuntimeDraft>(key: K, value: RuntimeDraft[K]) {
    setDraft((current) => ({ ...current, [key]: value }));
  }

  function begin(kind: string) {
    if (operation.current) return false;
    operation.current = true;
    setBusy(kind);
    return true;
  }

  function end() {
    operation.current = false;
    setBusy('');
  }

  function sectionStatus(section: keyof typeof sectionFields) {
    if (busy === 'save') return '保存中';
    if (!data) return '待读取';
    const current = serialize(draft);
    const saved = serialize(toDraft(data));
    if (sectionFields[section].some(key => current[key] !== saved[key])) return '未保存';
    return data.source === 'server' ? '已保存' : '环境默认';
  }

  function applyResponse(nextData: RuntimeSettingsResponse) {
    const nextDraft = toDraft(nextData);
    setData(nextData);
    setDraft(nextDraft);
    setBaseline(JSON.stringify(serialize(nextDraft)));
  }

  async function load(explicit = false) {
    if (!begin('load')) return;
    try {
      if (explicit && dirty && !await confirmDialog({
        title: '重新读取基础连接配置？',
        body: '服务器配置将替换未保存的基础连接、挂载和可选服务输入，包括新填写的密钥。取消会保留全部草稿。',
        details: [{ label: '当前版本', value: String(data?.revision ?? '尚未读取') }],
        confirmText: '放弃基础配置草稿并重新读取', tone: 'normal',
      })) return;
      setNoticeIsTest(false);
      setNotice({ text: '正在读取基础连接配置…' });
      const resp = await request<RuntimeSettingsResponse | undefined>('/api/admin/runtime-settings', {
        sequenceKey: 'runtime-settings',
      });
      if (!resp || typeof resp.revision !== 'number' || typeof resp.openlist_api !== 'string') {
        setNotice({ text: '基础连接配置接口当前不可用。', tone: 'warning' });
        return;
      }
      if (explicit && testConfig) setTestInvalidated(true);
      applyResponse(resp);
      try {
        setOauth(await request<OfficialOAuthStatus>('/api/admin/quark-official/oauth', { sequenceKey: 'official-oauth-status' }));
      } catch (error) {
        if (!isAbort(error)) setOauth(null);
      }
      setNotice({
        text: `已读取${resp.source === 'server' ? '已保存' : '环境默认'}基础配置（版本 ${resp.revision}）。修改保存后立即热生效。`,
      });
    } catch (error) {
      if (!isAbort(error)) {
        setNotice({
          text: `${errorMessage(error)}${dirty ? ' 当前输入已保留。' : ''}`,
          tone: 'error',
        });
      }
    } finally {
      end();
    }
  }

  async function save(event: Event) {
    event.preventDefault();
    if (!data || !begin('save')) return;
    try {
      const payload = { revision: data.revision, ...serialize(draft) };
      const next = await request<RuntimeSettingsResponse>('/api/admin/runtime-settings', {
        method: 'PUT',
        body: JSON.stringify(payload),
        sequenceKey: 'runtime-settings-save',
      });
      applyResponse(next);
      feedback('save', {
        text: `基础连接配置已保存 · 版本 ${next.revision}（新输入密钥已清空并热生效）。`,
        tone: 'success',
      });
      notify('基础连接配置已保存并热生效。', 'success');
    } catch (error) {
      if (!isAbort(error)) {
        feedback('save', {
          text: `${errorMessage(error)} 当前输入已保留，新填写密钥未清空。若版本冲突，请先复制需保留内容，再重新读取并合并。`,
          tone: 'error',
        });
      }
    } finally {
      end();
    }
  }

  async function runTest(origin: HTMLElement) {
    if (!data || operation.current) return;
    if (dirty) {
      setNoticeIsTest(false);
      setNotice({ text: '当前有未保存修改，请先点击“保存基础配置”再测试连接。', tone: 'warning' });
      return;
    }
    if (!begin('test')) return;
    testOrigin.current = origin;
    setActiveDialog('test');
    setTestOpen(true);
    setTestResult(null);
    setTestConfig({ revision: data.revision, snapshot: baseline });
    setTestInvalidated(false);
    setNoticeIsTest(true);
    setTestNotice({ text: '正在只读检测 OpenList、夸克 Cookie、搜索源与 Jellyfin 连通性…' });
    try {
      const res = await request<TestResult>('/api/admin/runtime-settings/test', {
        method: 'POST',
        sequenceKey: 'runtime-settings-test',
      });
      setTestResult(res);
      setTestNotice({
        text: res.ok ? '夸克基础通道连接检测通过。其他网盘需分别检测。' : '夸克基础通道部分依赖尚未就绪，请查看检测明细。',
        tone: res.ok ? 'success' : 'warning',
      });
    } catch (error) {
      if (!isAbort(error)) {
        setTestNotice({ text: errorMessage(error), tone: 'error' });
      }
    } finally {
      end();
    }
  }

  async function saveCookie(event: Event) {
    event.preventDefault();
    if (!begin('cookie')) return;
    const raw = cookie.trim();
    setCookie('');
    setTestInvalidated(true);
    try {
      const res = await request<{ cookie_alive?: boolean; cookie_status?: string }>('/api/admin/cookie', {
        method: 'POST',
        body: JSON.stringify({ cookie: raw }),
        sequenceKey: 'runtime-cookie',
      });
      feedback('cookie', {
        text: res.cookie_alive
          ? '夸克 Cookie 已保存并验证有效。'
          : `夸克 Cookie 已保存，但验证未通过（${res.cookie_status || '请核对 Cookie 值'}）。`,
        tone: res.cookie_alive ? 'success' : 'warning',
      });
      const refreshed = await request<RuntimeSettingsResponse | undefined>('/api/admin/runtime-settings', {
        sequenceKey: 'runtime-settings',
      });
      if (refreshed && typeof refreshed.revision === 'number' && !dirty) {
        applyResponse(refreshed);
      } else if (refreshed && data) {
        setData({ ...data, secrets: refreshed.secrets, readiness: refreshed.readiness });
      }
    } catch (error) {
      if (!isAbort(error)) {
        feedback('cookie', { text: errorMessage(error), tone: 'error' });
      }
    } finally {
      end();
    }
  }

  async function startOfficialOAuth() {
    if (oauthBusy) return;
    const popup = window.open('about:blank', '_blank');
    if (popup) popup.opener = null;
    oauthPopup.current = popup;
    setOauthBusy(true);
    try {
      const started = await request<{ session_id: string; authorize_url: string; expires_in: number }>(
        '/api/admin/quark-official/oauth/start', { method: 'POST', sequenceKey: 'official-oauth-start' },
      );
      oauthSessionIdRef.current = started.session_id;
      setOauthSessionId(started.session_id);
      setOauthAuthorizeUrl(started.authorize_url);
      if (popup) popup.location.href = started.authorize_url;
      feedback('oauth', { text: '已打开夸克官方授权页。完成授权后返回此页面，系统会自动等待结果。', tone: 'warning' });
      const deadline = Date.now() + started.expires_in * 1000;
      let firstPoll = true;
      while (Date.now() < deadline) {
        if (!firstPoll) await new Promise((resolve) => window.setTimeout(resolve, 1500));
        firstPoll = false;
        if (oauthSessionIdRef.current !== started.session_id) return;
        const result = await request<{ state: string; configured?: boolean }>(
          '/api/admin/quark-official/oauth/poll', {
            method: 'POST', body: JSON.stringify({ session_id: started.session_id }), sequenceKey: 'official-oauth-poll',
          },
        );
        if (oauthSessionIdRef.current !== started.session_id) return;
        if (result.state === 'complete') {
          setOauthSessionId('');
          oauthSessionIdRef.current = '';
          setOauthAuthorizeUrl('');
          setOauth({ configured: true, source: 'server' });
          feedback('oauth', { text: '夸克官方授权已完成。Cookie 仍用于分享读取和转存后核验，两者职责不同。', tone: 'success' });
          notify('夸克官方授权已完成。', 'success');
          return;
        }
      }
      setOauthSessionId('');
      oauthSessionIdRef.current = '';
      feedback('oauth', { text: '授权等待已超时，请重新点击“开始官方授权”。', tone: 'warning' });
    } catch (error) {
      if (!isAbort(error)) feedback('oauth', { text: `官方授权失败：${errorMessage(error)}`, tone: 'error' });
    } finally {
      setOauthBusy(false);
      oauthPopup.current = null;
    }
  }

  async function cancelOfficialOAuth() {
    const sessionId = oauthSessionIdRef.current;
    setOauthSessionId('');
    oauthSessionIdRef.current = '';
    setOauthAuthorizeUrl('');
    oauthPopup.current?.close();
    oauthPopup.current = null;
    if (sessionId) {
      try {
        await request('/api/admin/quark-official/oauth/cancel', {
          method: 'POST', body: JSON.stringify({ session_id: sessionId }), sequenceKey: 'official-oauth-cancel',
        });
      } catch (error) {
        if (!isAbort(error)) feedback('oauth', { text: `取消授权等待失败：${errorMessage(error)}`, tone: 'error' });
      }
    }
    setOauthBusy(false);
    feedback('oauth', { text: '已取消本次官方授权等待。', tone: 'warning' });
  }

  useEffect(() => {
    void load();
  }, []);

  const r = data?.readiness;
  const s = data?.secrets;
  const next = r && [
    { ready: r.openlist_configured, id: 'openlist', label: '连接 OpenList' },
    { ready: r.quark_cookie_configured, id: 'cookie', label: '配置夸克账号' },
    { ready: r.tmdb_configured, id: 'cinema', label: '配置 TMDB 搜片' },
  ].find(step => !step.ready);

  return <div id="runtimeSetupSection" class="stack runtime-setup">
    <header class="section-head">
      <div>
        <h2>基础连接</h2>
        <p class="muted">保存后立即生效。已有凭据不会回显，留空可保留原值。</p>
      </div>
      <div class="toolbar">
        <button id="runtimeReload" type="button" disabled={Boolean(busy)} onClick={() => void load(true)}>重新读取</button>
        <button id="runtimeGotoSources" type="button" onClick={() => void navigate('#sources')}>前往搜索源配置</button>
      </div>
    </header>

    {next && <div id="runtimeFirstSteps" class="section-head notice">
      <div>
        <strong>首次接入夸克</strong>
        <p>在 OpenList 挂载夸克，核对读写路径并验证同一账号的 Cookie。按片名搜电影或剧集还需 TMDB Key。</p>
      </div>
      <button id="runtimeNextStep" type="button" class="button-primary" disabled={Boolean(busy)}
        aria-haspopup="dialog" onClick={() => dialogState(next.id).onOpenChange(true)}>{next.label}</button>
    </div>}
    {r && <div id="runtimeReadiness">
      <ObiStrip items={[
        { label: '夸克基础通道', value: r.core_ready ? '基础配置就绪' : '基础配置待完善', tone: r.core_ready ? 'good' : 'warn' },
        { label: 'OpenList', value: r.openlist_configured ? '已配置' : '待填写密码/地址', tone: r.openlist_configured ? 'good' : 'warn' },
        { label: '夸克 Cookie', value: r.quark_cookie_configured ? '已配置' : '待填写', tone: r.quark_cookie_configured ? 'good' : 'warn' },
        { label: '搜索源', value: r.search_sources_configured ? `已启用 ${r.search_enabled_count} 节点` : '待启用', tone: r.search_sources_configured ? 'good' : 'warn' },
        { label: 'TMDB / Jellyfin', value: `${r.tmdb_configured ? 'TMDB ✓' : '搜片待配置'} · ${r.jellyfin_configured ? 'Jellyfin ✓' : '独立播放'}`, tone: 'normal' },
        { label: 'AI 智能搜片', value: r.ai_configured ? '已启用' : '拼音与规则模式', tone: r.ai_configured ? 'good' : 'normal' },
      ]} />
      <p id="runtimeReadinessHelp" class="muted">这里显示当前生效的夸克基础配置，连接是否可用需另行检测；其他网盘在各自接入项配置并检测。
        {!r.openlist_configured && ' 请先在“OpenList 连接”填写服务地址与管理员凭据。'}
        {!r.quark_cookie_configured && ' 请在“夸克账号 Cookie”中保存并验证 Cookie。'}
        {!r.search_sources_configured && ' 搜索源尚未启用，请前往搜索源配置。'}
      </p>
    </div>}

    <LocalNotice id="runtimeMessage" value={noticeIsTest ? currentTestNotice : notice} />

    {testNotice.text && <button id="runtimeTestLastResult" type="button" class="button-secondary"
      onClick={event => { testOrigin.current = event.currentTarget; setActiveDialog('test'); setTestOpen(true); }}>查看最近连接检测{staleTest ? '（当前待检测）' : ''}</button>}
    {testOpen && activeDialog === 'test' && <BusinessDialog id="runtimeTestDialog" titleId="runtimeTestTitle" title="基础连接检测"
      closeId="runtimeTestClose" returnFocus={testOrigin.current}
      fallbackFocus={() => document.getElementById('runtimeTestLastResult')} onClose={() => { setTestOpen(false); setActiveDialog(''); }}>
    <LocalNotice id="runtimeTestMessage" value={currentTestNotice} />
    {testResult && <div id="runtimeTestResult" class="notice">
      <strong>{staleTest ? '历史连接检测结果' : '最近连接检测结果'}（基础配置版本 {testConfig?.revision}）：</strong>
      <span>OpenList：{testResult.openlist.ok ? '通过' : '失败'}（{testResult.openlist.detail}） · </span>
      <span>夸克：{testResult.quark.ok ? '有效' : '未就绪'}（{testResult.quark.detail}） · </span>
      <span>搜索源：{testResult.search.detail} · </span>
      <span>Jellyfin：{testResult.jellyfin.detail}</span>
      {testResult.ai && <span> · AI：{testResult.ai.detail}</span>}
    </div>}
    <p class="muted">关闭只收起检测窗口，检查仍会继续。可在本页再次查看结果。</p>
    </BusinessDialog>}

    <form id="runtimeConfigForm" onSubmit={(event) => void save(event)} aria-busy={Boolean(busy)} class="stack">
      <fieldset id="runtimeFields" disabled={!data} class="stack">
        <DialogDisclosure id="runtimeOpenList" className="section settings-section" title="OpenList 连接" disabled={Boolean(busy)}
          {...dialogState('openlist')}
          label={<span class="setting-entry"><strong>OpenList 连接</strong><small>{draft.openlist_api || '填写服务地址与管理员账号'} · {sectionStatus('openlist')}</small></span>}>
        <p class="muted">连接服务地址、播放器地址和管理员账号。</p>
        <div class="form-grid">
          <label class="field">OpenList 服务地址（OPENLIST_API）
            <input id="rt-openlist_api" type="url" required placeholder="http://openlist:5244 或 http://127.0.0.1:5244"
              value={draft.openlist_api} onInput={(e) => update('openlist_api', e.currentTarget.value)} />
            <small class="muted">Quark-VOD 服务端访问 OpenList 的地址（容器编排通常为 http://openlist:5244）。</small>
          </label>
          <label class="field">OpenList 播放器地址（OPENLIST_PUBLIC）
            <input id="rt-openlist_public" type="url" required placeholder="http://宿主机IP:5244"
              value={draft.openlist_public} onInput={(e) => update('openlist_public', e.currentTarget.value)} />
            <small class="muted">填播放器能访问的 OpenList 地址。全家桶默认通过上方服务地址在容器内读取文件。</small>
            {loopback(draft.openlist_public) && <small id="runtimeAddressHint" class="notice warning">
              此地址仅供本机播放。电视或手机访问时，先将 VOD_PUBLISH_ADDRESS 设为宿主机局域网 IP 并重建容器，再核对两个对外地址。
            </small>}
          </label>
          <label class="field">OpenList 管理员用户名
            <input id="rt-openlist_admin_user" required value={draft.openlist_admin_user}
              onInput={(e) => update('openlist_admin_user', e.currentTarget.value)} />
          </label>
          <div class="field">
            <label htmlFor="rt-openlist_admin_pass">OpenList 管理员密码（{s?.openlist_pass_configured ? '已配置' : '未配置'}）</label>
            <input id="rt-openlist_admin_pass" type="password" autoComplete="new-password"
              placeholder={s?.openlist_pass_configured ? '留空保留已有密码；填写可替换' : '填写 OpenList 登录密码'}
              value={draft.openlist_admin_pass} onInput={(e) => update('openlist_admin_pass', e.currentTarget.value)} />
            <label class="check">
              <input id="rt-clear_openlist_pass" type="checkbox" checked={draft.clear_openlist_pass}
                onChange={(e) => update('clear_openlist_pass', e.currentTarget.checked)} />
              清除已保存的 OpenList 密码
            </label>
          </div>
        </div>
        <LocalNotice id="runtimeOpenListMessage" value={saveNotice} />
        <button type="submit" class="button-primary" disabled={!dirty || Boolean(busy)}>保存基础配置</button>
        </DialogDisclosure>
        <DialogDisclosure id="runtimeMounts" className="section settings-section" title="网盘挂载与播放" disabled={Boolean(busy)}
          {...dialogState('mounts')}
          label={<span class="setting-entry"><strong>夸克挂载与播放</strong><small>{draft.quark_mount || '填写写入与播放路径'} · {sectionStatus('mounts')}</small></span>}>
        <p class="muted">全家桶新装可在 OpenList 挂载 /夸克网盘，读写共用同一目录。已有双挂载请保留原值，修改可能影响已保存文件的归属核验。</p>
        <button id="runtimeSameMount" type="button" class="button-secondary"
          disabled={!draft.quark_mount.trim() || Boolean(busy)
            || (draft.quark_mount === draft.quark_play_mount && draft.quark_vod_root === draft.quark_play_root)}
          onClick={() => setDraft(current => ({
            ...current, quark_play_mount: current.quark_mount, quark_play_root: current.quark_vod_root,
          }))}>将写入路径复制到播放路径</button>
        <div class="form-grid">
          <label class="field">夸克写入挂载路径（QUARK_MOUNT）
            <input id="rt-quark_mount" required value={draft.quark_mount}
              onInput={(e) => update('quark_mount', e.currentTarget.value)} />
          </label>
          <label class="field">夸克播放挂载路径（QUARK_PLAY_MOUNT）
            <input id="rt-quark_play_mount" required value={draft.quark_play_mount}
              onInput={(e) => update('quark_play_mount', e.currentTarget.value)} />
          </label>
          <label class="field">点播写入子目录（QUARK_VOD_ROOT，选填）
            <input id="rt-quark_vod_root" placeholder="留空默认为 <写入挂载>/点播"
              value={draft.quark_vod_root} onInput={(e) => update('quark_vod_root', e.currentTarget.value)} />
          </label>
          <label class="field">点播播放子目录（QUARK_PLAY_ROOT，选填）
            <input id="rt-quark_play_root" placeholder="留空默认为 <播放挂载>/点播"
              value={draft.quark_play_root} onInput={(e) => update('quark_play_root', e.currentTarget.value)} />
          </label>
          <label class="field field-wide">点播对外基础地址（PENDING_BASE_URL）
            <input id="rt-pending_base_url" type="url" required placeholder="http://宿主机IP:8099"
              value={draft.pending_base_url} onInput={(e) => update('pending_base_url', e.currentTarget.value)} />
            <small class="muted">生成 /play 或媒体代理链接时使用的地址；局域网设备播放时不能填 127.0.0.1。</small>
          </label>
        </div>

        <LocalNotice id="runtimeMountsMessage" value={saveNotice} />
        <button type="submit" class="button-primary" disabled={!dirty || Boolean(busy)}>保存基础配置</button>
        </DialogDisclosure>
        <DialogDisclosure id="runtimeCinema" className="section runtime-optional" title="可选影院与刮削 · TMDB / Jellyfin" disabled={Boolean(busy)}
          {...dialogState('cinema')} label={<span class="setting-entry"><strong>可选影院与刮削 · TMDB / Jellyfin</strong>
            <small>TMDB {s?.tmdb_key_configured ? '已配置' : '未配置'} · Jellyfin {draft.jellyfin_enabled ? '已启用' : '未启用'} · {sectionStatus('cinema')}</small>
          </span>}>
        <p class="muted">影院片名搜索、海报和季集资料需要 TMDB API Key。仅使用原始分享搜索可留空。Jellyfin 按需接入。</p>
        <div class="form-grid">
          <div class="field">
            <label htmlFor="rt-tmdb_api_key">TMDB API Key（{s?.tmdb_key_configured ? '已配置' : '未配置'}）</label>
            <input id="rt-tmdb_api_key" type="password" autoComplete="new-password"
              placeholder={s?.tmdb_key_configured ? '留空保留已有 Key；填写可替换' : '影院按片名搜片时必填'}
              value={draft.tmdb_api_key} onInput={(e) => update('tmdb_api_key', e.currentTarget.value)} />
            <label class="check">
              <input id="rt-clear_tmdb_api_key" type="checkbox" checked={draft.clear_tmdb_api_key}
                onChange={(e) => update('clear_tmdb_api_key', e.currentTarget.checked)} />
              清除已保存的 TMDB Key
            </label>
          </div>
          <div class="field">
            <label class="check">
              <input id="rt-jellyfin_enabled" type="checkbox" checked={draft.jellyfin_enabled}
                onChange={(e) => update('jellyfin_enabled', e.currentTarget.checked)} />
              启用 Jellyfin 媒体库与观看保护集成（VOD_JELLYFIN_ENABLED）
            </label>
            <small class="muted">独立点播模式无需开启；接入 Jellyfin 片库或开启维护清理前请启用并填写下方地址。</small>
          </div>
          <label class="field">Jellyfin 内网地址（JELLYFIN2_API_BASE）
            <input id="rt-jellyfin_api_base" type="url" required={draft.jellyfin_enabled}
              placeholder="http://jellyfin:8096 或 http://127.0.0.1:8097"
              value={draft.jellyfin_api_base} onInput={(e) => update('jellyfin_api_base', e.currentTarget.value)} />
          </label>
          <label class="field">Jellyfin 浏览器地址（VOD_JELLYFIN_PUBLIC_URL）
            <input id="rt-jellyfin_public_url" type="url" placeholder="选填，用于影视详情跳转直达 Jellyfin"
              value={draft.jellyfin_public_url} onInput={(e) => update('jellyfin_public_url', e.currentTarget.value)} />
          </label>
          <div class="field field-wide">
            <label htmlFor="rt-jellyfin_api_key">Jellyfin API Key（{s?.jellyfin_key_configured ? '已配置' : '未配置'}）</label>
            <input id="rt-jellyfin_api_key" type="password" autoComplete="new-password"
              placeholder={s?.jellyfin_key_configured ? '留空保留已有 Key；填写可替换' : '选填，启用 Jellyfin 集成时填写'}
              value={draft.jellyfin_api_key} onInput={(e) => update('jellyfin_api_key', e.currentTarget.value)} />
            <label class="check">
              <input id="rt-clear_jellyfin_api_key" type="checkbox" checked={draft.clear_jellyfin_api_key}
                onChange={(e) => update('clear_jellyfin_api_key', e.currentTarget.checked)} />
              清除已保存的 Jellyfin Key
            </label>
          </div>
        </div>

        <LocalNotice id="runtimeCinemaMessage" value={saveNotice} />
        <button type="submit" class="button-primary" disabled={!dirty || Boolean(busy)}>保存基础配置</button>
        </DialogDisclosure>
        <DialogDisclosure id="runtimeAi" className="section runtime-optional" title="AI 智能搜片与文件名识别" disabled={Boolean(busy)}
          {...dialogState('ai')} label={<span class="setting-entry"><strong>AI 智能搜片与文件名识别</strong>
            <small>{draft.ai_enabled ? `已启用 · ${draft.ai_model || '待填写模型'}` : '未启用 · 使用拼音与规则模式'} · {sectionStatus('ai')}</small>
          </span>}>
        <p class="muted">选填模型接口与凭据；任务中心的 AI 计划独立控制。</p>
        <div class="form-grid">
          <div class="field field-wide">
            <label class="check">
              <input id="rt-ai_enabled" type="checkbox" checked={draft.ai_enabled}
                onChange={(e) => update('ai_enabled', e.currentTarget.checked)} />
              启用 AI 智能搜片与识别（AI_PARSE_ENABLED）
            </label>
            <small class="muted">开启后可在错别字纠偏、缩写补全、网盘杂乱标题重排与剧集识别时调用下方 OpenAI 兼容模型；关闭或失败时自动回退本地拼音与规则引擎。</small>
          </div>
          <label class="field">AI 接口地址（AI_PARSE_BASE_URL）
            <input id="rt-ai_base_url" type="url" required={draft.ai_enabled}
              placeholder="如 http://127.0.0.1:8317/v1 或 https://api.openai.com/v1"
              value={draft.ai_base_url} onInput={(e) => update('ai_base_url', e.currentTarget.value)} />
          </label>
          <label class="field">模型名称（AI_PARSE_MODEL）
            <input id="rt-ai_model" required={draft.ai_enabled} placeholder="如 deepseek-chat / gpt-4o-mini"
              value={draft.ai_model} onInput={(e) => update('ai_model', e.currentTarget.value)} />
          </label>
          <div class="field field-wide">
            <label htmlFor="rt-ai_api_key">AI API Key（{s?.ai_key_configured ? '已配置' : '未配置'}）</label>
            <input id="rt-ai_api_key" type="password" autoComplete="new-password"
              placeholder={s?.ai_key_configured ? '留空保留已有 Key；填写可替换' : '选填；使用本地免鉴权代理时可留空'}
              value={draft.ai_api_key} onInput={(e) => update('ai_api_key', e.currentTarget.value)} />
            <label class="check">
              <input id="rt-clear_ai_api_key" type="checkbox" checked={draft.clear_ai_api_key}
                onChange={(e) => update('clear_ai_api_key', e.currentTarget.checked)} />
              清除已保存的 AI API Key
            </label>
          </div>
        </div>

        <LocalNotice id="runtimeAiMessage" value={saveNotice} />
        <button type="submit" class="button-primary" disabled={!dirty || Boolean(busy)}>保存基础配置</button>
        </DialogDisclosure>
        <div class="toolbar save-bar">
          <button id="runtimeSave" type="submit" class="button button-primary" disabled={!dirty || Boolean(busy)}>保存基础配置</button>
          <button id="runtimeTest" type="button" disabled={Boolean(busy) || !data} onClick={event => void runTest(event.currentTarget)}>测试连接</button>
          <span class={dirty ? 'dirty-indicator' : 'muted'} role="status">{busy === 'save' ? '正在保存基础配置…'
            : dirty ? '基础配置有未保存修改。' : data ? `基础配置已同步（版本 ${data.revision}）。` : '基础配置尚未读取。'}</span>
        </div>
      </fieldset>
    </form>

    <DialogDisclosure id="runtimeCookie" title="夸克账号 Cookie" className="section settings-disclosure"
      {...dialogState('cookie')}
      disabled={Boolean(busy)} label={`夸克账号 Cookie · ${s?.quark_cookie_configured ? '已配置' : '待配置'}`}>
    <form id="runtimeCookieForm" onSubmit={(event) => void saveCookie(event)} class="stack runtime-cookie">
      <label class="field">粘贴夸克 Cookie 请求头
        <textarea id="rt-cookie" rows={3} required autoComplete="off" autoCapitalize="off" spellcheck={false}
          placeholder="提交后立即保存为 0600 文件并校验活性，输入框立即清空"
          value={cookie} onInput={(e) => setCookie(e.currentTarget.value)} />
      </label>
      <div class="toolbar">
        <button id="runtimeSaveCookie" type="submit" class="button-secondary" disabled={Boolean(busy) || !cookie.trim()}>保存并验证 Cookie</button>
      </div>
      <LocalNotice id="runtimeCookieMessage" value={cookieNotice} />
    </form>
    </DialogDisclosure>

    <DialogDisclosure id="quarkOfficialOAuth" title="夸克官方 Skill 授权（OAuth）" className="section settings-disclosure"
      {...dialogState('oauth')} label={<span class="setting-entry"><strong>夸克官方 Skill 授权（OAuth）</strong>
        <small>{oauthBusy ? '等待官方授权完成' : oauth?.configured ? '授权状态正常' : '需要时可发起官方授权'}</small>
      </span>}>
      <p class="muted">用于官方开放接口写入和转存。授权令牌仅保存在服务端私密配置中，不会进入浏览器存储；现有 Cookie 不会被替换。</p>
      <div class="toolbar">
        <span class={'chip ' + (oauth?.configured ? 'complete' : 'unconfigured')}>{oauth?.configured ? `已授权（${oauth.source === 'environment' ? '环境变量' : '服务端保存'}）` : '尚未授权'}</span>
        <button id="quarkOfficialOAuthStart" type="button" class="button-secondary" disabled={oauthBusy || Boolean(busy)} onClick={() => void startOfficialOAuth()}>
          {oauthBusy ? '等待官方授权…' : oauth?.configured ? '重新授权' : '开始官方授权'}
        </button>
        {oauthBusy && <button id="quarkOfficialOAuthCancel" type="button" onClick={() => void cancelOfficialOAuth()}>取消等待</button>}
      </div>
      {oauthBusy && oauthAuthorizeUrl && <p class="muted">如果授权页未自动打开，请<a href={oauthAuthorizeUrl} target="_blank" rel="noopener noreferrer">手动打开夸克官方授权页</a>。</p>}
      <LocalNotice id="quarkOfficialOAuthMessage" value={oauthNotice} />
      <small class="muted">请在夸克官方页面完成登录和授权；本页面不会显示授权码或 Token。完成后再按需测试转存。</small>
      {oauthBusy && <p class="muted">关闭保留授权等待；需要停止时请点击“取消等待”。</p>}
    </DialogDisclosure>
  </div>;
}
