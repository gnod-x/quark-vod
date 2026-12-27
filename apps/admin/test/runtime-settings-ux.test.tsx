import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, waitFor } from '@testing-library/preact';
import { RuntimeSetupSection } from '../src/pages/settings/RuntimeSetupSection';
import { createDirtyRegistry } from '../src/state/dirty';

const { request, confirm } = vi.hoisted(() => ({ request: vi.fn(), confirm: vi.fn() }));
vi.mock('../src/core/http', () => ({ api: request }));
vi.mock('../src/state/dialog', () => ({ confirmDialog: confirm, cancelDialogs: vi.fn() }));
vi.mock('../src/state/router', () => ({ navigate: vi.fn(async () => true) }));
vi.mock('../src/state/feedback', () => ({ notify: vi.fn() }));

function configuration(revision = 1, openlistApi = 'http://openlist:5244') {
  return {
    revision, source: 'server', openlist_api: openlistApi,
    openlist_public: 'http://player.invalid:5244', openlist_admin_user: 'admin',
    quark_mount: '/夸克写入', quark_play_mount: '/夸克播放',
    quark_vod_root: '/夸克写入/点播', quark_play_root: '/夸克播放/点播',
    pending_base_url: 'http://vod.invalid:8099',
    jellyfin_enabled: false, jellyfin_api_base: '', jellyfin_public_url: '',
    ai_enabled: false, ai_base_url: '', ai_model: '',
    secrets: {
      openlist_pass_configured: false, quark_cookie_configured: false,
      tmdb_key_configured: false, jellyfin_key_configured: false, ai_key_configured: false,
    },
    readiness: {
      openlist_configured: false, quark_cookie_configured: false,
      search_sources_configured: false, search_enabled_count: 0,
      tmdb_configured: false, jellyfin_configured: false, ai_configured: false, core_ready: false,
    },
  };
}

const passedCheck = {
  ok: true,
  openlist: { ok: true, detail: '合成 OpenList 登录正常' },
  quark: { ok: true, detail: '合成 Cookie 有效' },
  jellyfin: { enabled: false, ok: true, detail: '未启用' },
  search: { ok: true, enabled_count: 1, detail: '合成节点可用' },
};

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

const element = (id: string) => document.getElementById(id)!;
const field = (id: string) => element(id) as HTMLInputElement;
const click = (id: string) => fireEvent.click(element(id));
const change = (id: string, value: string) => fireEvent.input(field(id), { target: { value } });
const runtimeReads = () => request.mock.calls.filter(([path, options]) => path === '/api/admin/runtime-settings' && !options?.method);
const writes = (path: string) => request.mock.calls.filter(([target, options]) => target === path && options?.method);

let server = configuration();
beforeEach(() => {
  server = configuration();
  confirm.mockReset();
  confirm.mockResolvedValue(false);
  request.mockReset();
  request.mockImplementation(async (path: string, options?: RequestInit) => {
    if (path === '/api/admin/runtime-settings') {
      if (options?.method === 'PUT') {
        const body = JSON.parse(String(options.body));
        server = configuration(server.revision + 1, body.openlist_api);
      }
      return server;
    }
    if (path === '/api/admin/quark-official/oauth') return { configured: false, source: 'none' };
    if (path === '/api/admin/runtime-settings/test') return passedCheck;
    if (path === '/api/admin/cookie') return { cookie_alive: true, cookie_status: 'ok' };
    throw new Error('Unexpected fixture endpoint: ' + path);
  });
});

async function loaded() {
  await waitFor(() => expect(field('rt-openlist_api').value).toBe(server.openlist_api));
  await waitFor(() => expect(field('runtimeReload').disabled).toBe(false));
}

async function finishCheck() {
  click('runtimeTest');
  await waitFor(() => expect(element('runtimeTestMessage').textContent).toContain('夸克基础通道连接检测通过'));
  click('runtimeTestClose');
}

describe('基础连接草稿与检测结果', () => {
  it('新装指导指向实际表单，单挂载只同步当前草稿，保存前不发请求', async () => {
    server.openlist_public = 'http://127.0.0.1:5244';
    server.pending_base_url = 'http://localhost:8099';
    render(<RuntimeSetupSection />);
    await loaded();
    expect(element('runtimeFirstSteps').textContent).toContain('TMDB');
    click('runtimeNextStep');
    await waitFor(() => expect(element('runtimeOpenListDialog').hasAttribute('open')).toBe(true));
    expect(element('runtimeAddressHint').textContent).toContain('本机');
    click('runtimeOpenListClose');
    click('runtimeMountsTrigger');
    change('rt-quark_mount', '/我的挂载');
    change('rt-quark_vod_root', '/我的挂载/电影');
    click('runtimeSameMount');
    expect(field('rt-quark_play_mount').value).toBe('/我的挂载');
    expect(field('rt-quark_play_root').value).toBe('/我的挂载/电影');
    expect(writes('/api/admin/runtime-settings')).toHaveLength(0);
    expect(field('runtimeSave').disabled).toBe(false);
  });

  it('影院片名搜索提示在完成其他基础项后仍可直接进入 TMDB 配置', async () => {
    Object.assign(server.readiness, {
      openlist_configured: true, quark_cookie_configured: true, search_sources_configured: true, core_ready: true,
    });
    render(<RuntimeSetupSection />);
    await loaded();
    expect(element('runtimeNextStep').textContent).toContain('TMDB');
    click('runtimeNextStep');
    await waitFor(() => expect(element('runtimeCinemaDialog').hasAttribute('open')).toBe(true));
    expect(element('runtimeAddressHint')).toBeNull();
  });

  it('取消显式重读不发请求，保留关闭窗口中的字段和所有新秘密草稿', async () => {
    const dirty = vi.fn();
    render(<RuntimeSetupSection onDirtyChange={dirty} />);
    await loaded();
    click('runtimeOpenListTrigger');
    change('rt-openlist_api', 'http://draft.invalid:5244');
    change('rt-openlist_admin_pass', 'synthetic-openlist-pass');
    click('runtimeOpenListClose');
    click('runtimeCinemaTrigger');
    change('rt-tmdb_api_key', 'synthetic-tmdb-key');
    change('rt-jellyfin_api_key', 'synthetic-jellyfin-key');
    click('runtimeCinemaClose');
    click('runtimeAiTrigger');
    change('rt-ai_api_key', 'synthetic-ai-key');
    click('runtimeAiClose');
    click('runtimeCookieTrigger');
    change('rt-cookie', 'synthetic-cookie');
    click('runtimeCookieClose');
    await waitFor(() => expect(dirty).toHaveBeenLastCalledWith(true));
    const callsBeforeReload = request.mock.calls.length;
    click('runtimeReload');
    await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
    await waitFor(() => expect(field('runtimeReload').disabled).toBe(false));
    expect(request.mock.calls).toHaveLength(callsBeforeReload);
    expect(field('rt-openlist_api').value).toBe('http://draft.invalid:5244');
    expect(field('rt-openlist_admin_pass').value).toBe('synthetic-openlist-pass');
    expect(field('rt-tmdb_api_key').value).toBe('synthetic-tmdb-key');
    expect(field('rt-jellyfin_api_key').value).toBe('synthetic-jellyfin-key');
    expect(field('rt-ai_api_key').value).toBe('synthetic-ai-key');
    expect(field('rt-cookie').value).toBe('synthetic-cookie');
    expect(element('runtimeOpenListTrigger').textContent).toContain('未保存');
  });

  it('确认等待期间同步阻止重复重读和保存，读取失败保留草稿，成功后才替换', async () => {
    const decision = deferred<boolean>();
    const reading = deferred<ReturnType<typeof configuration>>();
    let reads = 0;
    request.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path === '/api/admin/runtime-settings' && !options?.method) {
        reads++;
        if (reads === 2) return reading.promise;
        return reads === 1 ? server : configuration(2, 'http://server-new.invalid:5244');
      }
      if (path === '/api/admin/quark-official/oauth') return { configured: false, source: 'none' };
      throw new Error('Unexpected fixture endpoint: ' + path);
    });
    confirm.mockReturnValueOnce(decision.promise);
    render(<RuntimeSetupSection />);
    await loaded();
    click('runtimeOpenListTrigger');
    change('rt-openlist_api', 'http://draft.invalid:5244');
    change('rt-openlist_admin_pass', 'synthetic-new-pass');
    click('runtimeOpenListClose');
    click('runtimeReload');
    click('runtimeReload');
    fireEvent.submit(element('runtimeConfigForm'));
    expect(confirm).toHaveBeenCalledOnce();
    expect(runtimeReads()).toHaveLength(1);
    expect(writes('/api/admin/runtime-settings')).toHaveLength(0);
    await act(async () => { decision.resolve(true); });
    await waitFor(() => expect(runtimeReads()).toHaveLength(2));
    expect(field('rt-openlist_api').value).toBe('http://draft.invalid:5244');
    await act(async () => { reading.reject(new Error('合成读取失败')); });
    await waitFor(() => expect(element('runtimeMessage').textContent).toContain('当前输入已保留'));
    expect(field('rt-openlist_admin_pass').value).toBe('synthetic-new-pass');
    expect(runtimeReads()).toHaveLength(2);
    confirm.mockResolvedValueOnce(true);
    click('runtimeReload');
    await waitFor(() => expect(field('rt-openlist_api').value).toBe('http://server-new.invalid:5244'));
    expect(field('rt-openlist_admin_pass').value).toBe('');
    expect(runtimeReads()).toHaveLength(3);
  });

  it('关闭正在检测的窗口保留请求与结果，改草稿和保存新版本后旧成功变为历史记录', async () => {
    const checking = deferred<typeof passedCheck>();
    const defaultReply = request.getMockImplementation()!;
    request.mockImplementation((path: string, options?: RequestInit) => path === '/api/admin/runtime-settings/test'
      ? checking.promise : defaultReply(path, options));
    render(<RuntimeSetupSection />);
    await loaded();
    click('runtimeTest');
    await waitFor(() => expect(element('runtimeTestDialog').hasAttribute('open')).toBe(true));
    click('runtimeTestClose');
    const testCall = writes('/api/admin/runtime-settings/test')[0];
    expect((testCall?.[1]?.signal as AbortSignal).aborted).toBe(false);
    await act(async () => { checking.resolve(passedCheck); });
    await waitFor(() => expect(element('runtimeMessage').textContent).toContain('基础配置版本 1'));
    click('runtimeTestLastResult');
    expect(element('runtimeTestResult').textContent).toContain('合成 OpenList 登录正常');
    expect(writes('/api/admin/runtime-settings/test')).toHaveLength(1);
    click('runtimeTestClose');
    click('runtimeOpenListTrigger');
    change('rt-openlist_api', 'http://changed.invalid:5244');
    click('runtimeOpenListClose');
    expect(element('runtimeMessage').textContent).toContain('当前有未保存修改');
    expect(element('runtimeMessage').querySelector('.success')).toBeNull();
    click('runtimeTestLastResult');
    expect(element('runtimeTestResult').textContent).toContain('历史连接检测结果（基础配置版本 1）');
    click('runtimeTestClose');
    click('runtimeOpenListTrigger');
    fireEvent.submit(element('runtimeConfigForm'));
    await waitFor(() => expect(element('runtimeOpenListMessage').textContent).toContain('版本 2'));
    click('runtimeOpenListClose');
    click('runtimeTestLastResult');
    expect(element('runtimeTestMessage').textContent).toContain('当前配置需重新检测');
    expect(element('runtimeTestMessage').querySelector('.success')).toBeNull();
    expect(element('runtimeTestResult').textContent).toContain('合成 OpenList 登录正常');
  });

  it('重读新revision或同revision不同已保存快照后，旧结果不能表示当前配置已通过', async () => {
    const oauthReading = deferred<{ configured: boolean; source: string }>();
    let oauthReads = 0;
    const defaultReply = request.getMockImplementation()!;
    request.mockImplementation((path: string, options?: RequestInit) => path === '/api/admin/quark-official/oauth' && ++oauthReads === 2
      ? oauthReading.promise : defaultReply(path, options));
    render(<RuntimeSetupSection />);
    await loaded();
    await finishCheck();
    server = configuration(2, 'http://revision-two.invalid:5244');
    click('runtimeReload');
    await waitFor(() => expect(field('rt-openlist_api').value).toBe(server.openlist_api));
    expect(element('runtimeMessage').textContent).toContain('正在读取基础连接配置');
    expect(element('runtimeMessage').querySelector('.success')).toBeNull();
    await act(async () => { oauthReading.resolve({ configured: false, source: 'none' }); });
    await waitFor(() => expect(field('runtimeReload').disabled).toBe(false));
    expect(confirm).not.toHaveBeenCalled();
    click('runtimeTestLastResult');
    expect(element('runtimeTestMessage').textContent).toContain('上次检测基于基础配置版本 1');
    expect(element('runtimeTestMessage').querySelector('.success')).toBeNull();
    click('runtimeTestClose');
    await finishCheck();
    server = configuration(2, 'http://same-revision-new-snapshot.invalid:5244');
    click('runtimeReload');
    await waitFor(() => expect(field('rt-openlist_api').value).toBe(server.openlist_api));
    click('runtimeTestLastResult');
    expect(element('runtimeTestMessage').textContent).toContain('上次检测基于基础配置版本 2');
    expect(element('runtimeTestMessage').textContent).toContain('当前配置需重新检测');
    expect(element('runtimeTestMessage').querySelector('.success')).toBeNull();
  });

  it('409就近说明恢复路径，保留非秘密和基础密钥草稿且不自动重读或重试', async () => {
    const defaultReply = request.getMockImplementation()!;
    request.mockImplementation((path: string, options?: RequestInit) => path === '/api/admin/runtime-settings' && options?.method === 'PUT'
      ? Promise.reject(Object.assign(new Error('基础配置版本冲突'), { status: 409 })) : defaultReply(path, options));
    render(<RuntimeSetupSection />);
    await loaded();
    click('runtimeOpenListTrigger');
    change('rt-openlist_api', 'http://kept-draft.invalid:5244');
    change('rt-openlist_admin_pass', 'synthetic-conflict-pass');
    fireEvent.submit(element('runtimeConfigForm'));
    await waitFor(() => expect(element('runtimeOpenListMessage').textContent).toContain('当前输入已保留，新填写密钥未清空'));
    expect(element('runtimeOpenListMessage').querySelector('[role="alert"]')).not.toBeNull();
    click('runtimeOpenListClose');
    click('runtimeOpenListTrigger');
    expect(field('rt-openlist_api').value).toBe('http://kept-draft.invalid:5244');
    expect(field('rt-openlist_admin_pass').value).toBe('synthetic-conflict-pass');
    expect(runtimeReads()).toHaveLength(1);
    expect(writes('/api/admin/runtime-settings')).toHaveLength(1);
    expect(JSON.parse(String(writes('/api/admin/runtime-settings')[0]?.[1]?.body)).revision).toBe(1);
  });

  it('Cookie提交立即清空，内部状态刷新不确认或覆盖基础草稿，并使旧检测待重新核验', async () => {
    const savingCookie = deferred<{ cookie_alive: boolean; cookie_status: string }>();
    const defaultReply = request.getMockImplementation()!;
    request.mockImplementation((path: string, options?: RequestInit) => path === '/api/admin/cookie'
      ? savingCookie.promise : defaultReply(path, options));
    render(<RuntimeSetupSection />);
    await loaded();
    expect(element('runtimeReadiness').textContent).toContain('夸克基础通道');
    expect(element('runtimeReadinessHelp').textContent).toContain('其他网盘在各自接入项配置并检测');
    expect(element('runtimeReadinessHelp').textContent).toContain('填写服务地址与管理员凭据');
    await finishCheck();
    click('runtimeOpenListTrigger');
    change('rt-openlist_api', 'http://cookie-refresh-draft.invalid:5244');
    change('rt-openlist_admin_pass', 'synthetic-kept-pass');
    click('runtimeOpenListClose');
    click('runtimeCookieTrigger');
    change('rt-cookie', 'synthetic-cookie-submit');
    fireEvent.submit(element('runtimeCookieForm'));
    fireEvent.submit(element('runtimeCookieForm'));
    await waitFor(() => expect(field('rt-cookie').value).toBe(''));
    expect(writes('/api/admin/cookie')).toHaveLength(1);
    await act(async () => { savingCookie.resolve({ cookie_alive: true, cookie_status: 'ok' }); });
    await waitFor(() => expect(runtimeReads()).toHaveLength(2));
    await waitFor(() => expect(field('runtimeReload').disabled).toBe(false));
    expect(confirm).not.toHaveBeenCalled();
    expect(field('rt-openlist_api').value).toBe('http://cookie-refresh-draft.invalid:5244');
    expect(field('rt-openlist_admin_pass').value).toBe('synthetic-kept-pass');
    click('runtimeCookieClose');
    click('runtimeOpenListTrigger');
    change('rt-openlist_api', server.openlist_api);
    change('rt-openlist_admin_pass', '');
    click('runtimeOpenListClose');
    click('runtimeTestLastResult');
    expect(element('runtimeTestMessage').textContent).toContain('当前配置需重新检测');
    expect(element('runtimeTestMessage').querySelector('.success')).toBeNull();
  });

  it('同revision同公开快照的显式重读也保守失效旧检测，不宣称只写凭据已知变化', async () => {
    render(<RuntimeSetupSection />);
    await loaded();
    await finishCheck();
    const readRevision = server.revision;
    const publicSnapshot = JSON.stringify(server);
    click('runtimeReload');
    await waitFor(() => expect(runtimeReads()).toHaveLength(2));
    await waitFor(() => expect(field('runtimeReload').disabled).toBe(false));
    expect(server.revision).toBe(readRevision);
    expect(JSON.stringify(server)).toBe(publicSnapshot);
    click('runtimeTestLastResult');
    expect(element('runtimeTestMessage').textContent).toContain('上次检测基于基础配置版本 1');
    expect(element('runtimeTestMessage').textContent).toContain('当前配置需重新检测');
    expect(element('runtimeTestMessage').textContent).not.toContain('已变化');
    expect(element('runtimeTestMessage').querySelector('.success')).toBeNull();
    expect(element('runtimeTestResult').textContent).toContain('历史连接检测结果');
    expect(element('runtimeTestResult').textContent).toContain('合成 OpenList 登录正常');
    expect(writes('/api/admin/runtime-settings/test')).toHaveLength(1);
  });

  it('取消或失败的显式重读保留草稿与原检测归属，恢复原草稿后仍可核对原结果', async () => {
    render(<RuntimeSetupSection />);
    await loaded();
    await finishCheck();
    click('runtimeOpenListTrigger');
    change('rt-openlist_api', 'http://cancel-kept.invalid:5244');
    change('rt-openlist_admin_pass', 'synthetic-cancel-kept-pass');
    click('runtimeOpenListClose');
    const callsBeforeReload = request.mock.calls.length;
    click('runtimeReload');
    await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
    await waitFor(() => expect(field('runtimeReload').disabled).toBe(false));
    expect(request.mock.calls).toHaveLength(callsBeforeReload);
    expect(field('rt-openlist_api').value).toBe('http://cancel-kept.invalid:5244');
    expect(field('rt-openlist_admin_pass').value).toBe('synthetic-cancel-kept-pass');
    const defaultReply = request.getMockImplementation()!;
    request.mockImplementation((path: string, options?: RequestInit) => path === '/api/admin/runtime-settings' && !options?.method
      ? Promise.reject(new Error('合成重读失败')) : defaultReply(path, options));
    confirm.mockResolvedValueOnce(true);
    click('runtimeReload');
    await waitFor(() => expect(element('runtimeMessage').textContent).toContain('合成重读失败'));
    expect(field('rt-openlist_api').value).toBe('http://cancel-kept.invalid:5244');
    expect(field('rt-openlist_admin_pass').value).toBe('synthetic-cancel-kept-pass');
    click('runtimeOpenListTrigger');
    change('rt-openlist_api', server.openlist_api);
    change('rt-openlist_admin_pass', '');
    click('runtimeOpenListClose');
    click('runtimeTestLastResult');
    expect(element('runtimeTestMessage').textContent).toContain('基础配置版本 1');
    expect(element('runtimeTestMessage').textContent).toContain('夸克基础通道连接检测通过');
    expect(element('runtimeTestMessage').querySelector('.success')).not.toBeNull();
    expect(element('runtimeTestResult').textContent).toContain('最近连接检测结果');
    expect(element('runtimeTestResult').textContent).toContain('合成 OpenList 登录正常');
    expect(runtimeReads()).toHaveLength(2);
    expect(writes('/api/admin/runtime-settings/test')).toHaveLength(1);
  });

  it('独立Cookie草稿关闭后仍保护离页，取消保留输入且不触发无关基础配置重读确认', async () => {
    const { createRouter } = await vi.importActual<typeof import('../src/state/router')>('../src/state/router');
    const dirty = createDirtyRegistry();
    const savingCookie = deferred<{ cookie_alive: boolean; cookie_status: string }>();
    const defaultReply = request.getMockImplementation()!;
    request.mockImplementation((path: string, options?: RequestInit) => path === '/api/admin/cookie'
      ? savingCookie.promise : defaultReply(path, options));
    window.history.replaceState(null, '', '#configuration');
    const router = createRouter({ dirtyRegistry: dirty, confirmLeave: confirm });
    await router.start();
    const view = render(<RuntimeSetupSection onDirtyChange={value => dirty.set('runtime-draft', value, 'configuration')} />);
    try {
      await loaded();
      click('runtimeCookieTrigger');
      change('rt-cookie', 'synthetic-standalone-cookie');
      click('runtimeCookieClose');
      await waitFor(() => expect(dirty.isDirty('configuration')).toBe(true));
      expect(await router.navigate('#cinema')).toBe(false);
      expect(confirm).toHaveBeenCalledOnce();
      expect(location.hash).toBe('#configuration');
      expect(field('rt-cookie').value).toBe('synthetic-standalone-cookie');
      click('runtimeReload');
      await waitFor(() => expect(runtimeReads()).toHaveLength(2));
      await waitFor(() => expect(field('runtimeReload').disabled).toBe(false));
      expect(confirm).toHaveBeenCalledOnce();
      expect(field('rt-cookie').value).toBe('synthetic-standalone-cookie');
      expect(dirty.isDirty('configuration')).toBe(true);
      click('runtimeCookieTrigger');
      fireEvent.submit(element('runtimeCookieForm'));
      await waitFor(() => expect(field('rt-cookie').value).toBe(''));
      await waitFor(() => expect(dirty.isDirty('configuration')).toBe(false));
      expect(writes('/api/admin/cookie')).toHaveLength(1);
      expect(JSON.parse(String(writes('/api/admin/cookie')[0]?.[1]?.body)).cookie).toBe('synthetic-standalone-cookie');
      await act(async () => { savingCookie.resolve({ cookie_alive: true, cookie_status: 'ok' }); });
      await waitFor(() => expect(field('runtimeReload').disabled).toBe(false));
    } finally {
      view.unmount();
      router.destroy();
      window.history.replaceState(null, '', '#cinema');
    }
  });
});
