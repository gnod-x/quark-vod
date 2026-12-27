import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/preact';
import { backgroundJob, health, session } from '../src/state/session';
import { ConnectScreen } from '../src/components/ConnectScreen';
import ConfigurationPage from '../src/pages/settings/ConfigurationPage';
import NotificationsPage,
{
  validateNotification
} from '../src/pages/settings/NotificationsPage';
import SourcesPage from '../src/pages/settings/SourcesPage';
import CinemaPage,
{
  safeCinemaPlayUrl
} from '../src/pages/cinema/CinemaPage';
import { adminAttentionCount } from '../src/state/workspace';
import { resetCinemaHistory } from '../src/state/cinemaHistory';
import { startRouter, stopRouter, visitCinema } from '../src/state/router';
import { notify } from '../src/state/feedback';
const {
  request,
  confirm
} = vi.hoisted(() => ({
      request: vi.fn(),
      confirm: vi.fn()
    }));
vi.mock('../src/core/http',
  () => ({
      api: request
    }));
vi.mock('../src/state/dialog',
  () => ({
      confirmDialog: confirm,
      cancelDialogs: vi.fn()
    }));
vi.mock('../src/state/feedback',
  () => ({
      clearNotifications: vi.fn(),
      notify: vi.fn()
    }));
vi.mock('../src/state/workspace', async importOriginal => ({
  ...await importOriginal<typeof import('../src/state/workspace')>(),
  maintainWork: vi.fn(async () => true),
}));
const configuration = {
  revision: 2,
  rss_url: 'https://feed.invalid/rss',
  douban_feeds: [],
  telegram_allowed_chat_ids: [],
  wecom_corp_id: '',
  integrations: {
    jellyfin_href: '',
    cinema_href: '',
    iptv_href: '',
    danmaku_href: ''
  },
  secrets: {
  }
};
const runtimeConfiguration = {
  revision: 1,
  source: 'environment',
  openlist_api: 'http://openlist:5244',
  openlist_public: 'http://127.0.0.1:5244',
  openlist_admin_user: 'admin',
  quark_mount: '/夸克网盘',
  quark_play_mount: '/夸克',
  quark_vod_root: '/夸克网盘/点播',
  quark_play_root: '/夸克/点播',
  pending_base_url: 'http://127.0.0.1:8099',
  jellyfin_enabled: false,
  jellyfin_api_base: 'http://127.0.0.1:8097',
  jellyfin_public_url: '',
  ai_enabled: false,
  ai_base_url: '',
  ai_model: '',
  secrets: {
    openlist_pass_configured: false,
    quark_cookie_configured: false,
    tmdb_key_configured: false,
    jellyfin_key_configured: false,
    ai_key_configured: false
  },
  readiness: {
    openlist_configured: false,
    quark_cookie_configured: false,
    search_sources_configured: false,
    search_enabled_count: 0,
    tmdb_configured: false,
    jellyfin_configured: false,
    ai_configured: false,
    core_ready: false
  }
};
const notification = {
  revision: 5,
  source: 'server',
  viewing_enabled: true,
  telegram: {
    enabled: true,
    configured: true,
    token_configured: true,
    chat_id: '-10012'
  }
};
const item = {
  id: 42,
  title: '测试剧集',
  media_type: 'tv',
  year: 2026,
  poster: 'https://image.tmdb.org/t/p/w342/failure.jpg'
};
function catalogue(season = 1) {
  return {
    code: 0,
    item,
    season,
    seasons: [{
        number: 1
      },
      {
        number: 2
      }
    ],
    episodes: [{
        number: 2,
        name: '第二集',
        aired: true
      },
      {
        number: 3,
        name: '第三集',
        aired: true
      }
    ]
  };
}
const source = {
  token: 'synthetic-source',
  name: '测试剧集 S01E02',
  quality: {
    level: '4K'
  }
};
beforeEach(async () => {
    request.mockReset();
    confirm.mockReset();
    vi.mocked(notify).mockReset();
    confirm.mockResolvedValue(true);
    backgroundJob.value = null;
    resetCinemaHistory();
    window.history.replaceState(null, '', '#cinema');
    await startRouter();
    adminAttentionCount.value = 0;
    health.value = { status: '服务在线', version: '3.4.0', needsSetup: false };
    session.disconnect();
    vi.spyOn(HTMLMediaElement.prototype,
      'play').mockResolvedValue();
    vi.spyOn(HTMLMediaElement.prototype,
      'pause').mockImplementation(() => {
      });
    vi.spyOn(HTMLMediaElement.prototype,
      'load').mockImplementation(() => {
      });
  });
afterEach(() => {
    stopRouter();
    vi.unstubAllGlobals();
    health.value = { status: '服务在线', version: '3.4.0', needsSetup: false };
  });
describe('通知与设置版本保护',
  () => {
    it('校验token、chat ID与清除互斥，已有token不必重新填写',
      () => {
        const draft = {
          enabled: true,
          viewing: true,
          chat: '-10012',
          token: '',
          clear: false
        };
        expect(validateNotification(draft,
            true)).toBeNull();
        expect(validateNotification({
              ...draft,
              chat: '001'
            },
            true)?.field).toBe('notificationChat');
        expect(validateNotification({
              ...draft,
              clear: true
            },
            true)?.field).toBe('notificationEnabled');
        expect(validateNotification(draft,
            false)?.field).toBe('notificationToken');
      });
    it('集成设置提交读取revision，409保留输入且不重新读取覆盖',
      async () => {
        request.mockImplementation(async (path: string,
            options?: RequestInit) => {
            if (path === '/api/admin/runtime-settings') return runtimeConfiguration;
            if (options?.method === 'PUT') throw new Error('版本冲突');
            return configuration;
          });
        render(<ConfigurationPage />);
        const rss = await screen.findByDisplayValue(configuration.rss_url);
        fireEvent.input(rss,
          {
            target: {
              value: 'https://new.invalid/rss'
            }
          });
        fireEvent.submit(document.querySelector('#configurationForm')!);
        await waitFor(() => expect(document.querySelector('#configurationMessage')?.textContent).toContain('当前输入已保留'));
        expect((rss as HTMLInputElement).value).toBe('https://new.invalid/rss');
        const put = request.mock.calls.find(([path,
              options]) => path === '/api/admin/workbench/settings' && options?.method === 'PUT');
        expect(JSON.parse(String(put?.[1]?.body)).revision).toBe(2);
        expect(request.mock.calls.filter(([path,
                options]) => path === '/api/admin/workbench/settings' && !options?.method).length).toBe(1);
      });
    it('基础运行时配置保存携带revision并清空只写密钥，409保留输入',
      async () => {
        let conflict = true;
        request.mockImplementation(async (path: string, options?: RequestInit) => {
          if (path === '/api/admin/workbench/settings') return configuration;
          if (path === '/api/admin/runtime-settings' && options?.method === 'PUT') {
            if (conflict) throw new Error('基础连接配置已被其他会话更新');
            return {
              ...runtimeConfiguration,
              revision: 2,
              source: 'server',
              secrets: { ...runtimeConfiguration.secrets, openlist_pass_configured: true },
              readiness: { ...runtimeConfiguration.readiness, openlist_configured: true }
            };
          }
          if (path === '/api/admin/runtime-settings/test') {
            return {
              ok: true,
              openlist: { ok: true, detail: '登录正常' },
              quark: { ok: true, detail: '有效' },
              jellyfin: { enabled: false, ok: true, detail: '未启用' },
              search: { ok: true, enabled_count: 1, detail: '已启用 1 个搜索节点' }
            };
          }
          if (path === '/api/admin/cookie') {
            return { cookie_alive: true, cookie_status: 'ok' };
          }
          return runtimeConfiguration;
        });
        render(<ConfigurationPage />);
        const passInput = await screen.findByLabelText(/OpenList 管理员密码/) as HTMLInputElement;
        fireEvent.input(passInput, { target: { value: 'synthetic-pass-only' } });
        fireEvent.submit(document.querySelector('#runtimeConfigForm')!);
        await waitFor(() => expect(document.querySelector('#runtimeMessage')?.textContent).toContain('当前输入已保留'));
        expect(passInput.value).toBe('synthetic-pass-only');
        conflict = false;
        fireEvent.submit(document.querySelector('#runtimeConfigForm')!);
        await waitFor(() => expect(document.querySelector('#runtimeMessage')?.textContent).toContain('新输入密钥已清空'));
        expect(passInput.value).toBe('');
        fireEvent.click(document.querySelector('#runtimeTest')!);
        await waitFor(() => expect(document.querySelector('#runtimeTestResult')?.textContent).toContain('登录正常'));
        fireEvent.click(document.querySelector('#runtimeCookieTrigger')!);
        const cookieInput = document.querySelector<HTMLTextAreaElement>('#rt-cookie')!;
        fireEvent.input(cookieInput, { target: { value: 'synthetic-cookie-val' } });
        fireEvent.submit(document.querySelector('#runtimeCookieForm')!);
        await waitFor(() => expect(document.querySelector('#runtimeMessage')?.textContent).toContain('验证有效'));
        expect(cookieInput.value).toBe('');
      });
    it('从设置页启动官方夸克 OAuth，轮询完成后只展示授权状态',
      async () => {
        request.mockImplementation(async (path: string, options?: RequestInit) => {
          if (path === '/api/admin/workbench/settings') return configuration;
          if (path === '/api/admin/quark-official/oauth') return { configured: false, source: 'none' };
          if (path === '/api/admin/quark-official/oauth/start') {
            return { session_id: 'synthetic-session', authorize_url: 'https://pan.quark.cn/authorize', expires_in: 10 };
          }
          if (path === '/api/admin/quark-official/oauth/poll') return { state: 'complete', configured: true };
          return runtimeConfiguration;
        });
        const open = vi.fn(() => null);
        vi.stubGlobal('open', open);
        render(<ConfigurationPage />);
        await screen.findByText('尚未授权');
        await waitFor(() => expect((document.querySelector('#quarkOfficialOAuthStart') as HTMLButtonElement).disabled).toBe(false));
        fireEvent.click(document.querySelector('#quarkOfficialOAuthTrigger')!);
        fireEvent.click(document.querySelector('#quarkOfficialOAuthStart')!);
        await waitFor(() => expect(document.querySelector('#runtimeMessage')?.textContent).toContain('官方授权已完成'));
        expect(open).toHaveBeenCalledWith('about:blank', '_blank');
        expect(request).toHaveBeenCalledWith('/api/admin/quark-official/oauth/poll', expect.objectContaining({
          method: 'POST',
          body: JSON.stringify({ session_id: 'synthetic-session' })
        }));
        expect(document.querySelector('#quarkOfficialOAuth')?.textContent).toContain('已授权');
        expect(document.querySelector('#quarkOfficialOAuth')?.textContent).not.toContain('synthetic-session');
      });
    it('首次未配置令牌时展示初始化向导并完成后进入配置页',
      async () => {
        const fetchMock = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));
        vi.stubGlobal('fetch', fetchMock);
        request.mockImplementation(async () => ({}));
        health.value = { status: '服务在线 · 3.4.0', version: '3.4.0', needsSetup: true };
        render(<ConnectScreen />);
        expect(document.querySelector('#tokenConfirm')).not.toBeNull();
        expect(document.querySelector<HTMLInputElement>('#token')?.autocomplete).toBe('new-password');
        fireEvent.click(document.querySelector('#setupGenerateToken')!);
        const tok = (document.querySelector('#token') as HTMLInputElement).value;
        expect(tok.length).toBeGreaterThanOrEqual(32);
        fireEvent.submit(document.querySelector('#connect')!);
        await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
        await waitFor(() => expect(request).toHaveBeenCalledWith('/api/admin/overview'));
        expect((document.querySelector('#token') as HTMLInputElement).value).toBe('');
        expect(health.value.needsSetup).toBe(false);
        expect(notify).toHaveBeenCalledWith('管理员令牌已初始化，请在下方完成基础连接配置。', 'success');
      });
    it('首次配置拒绝 Unicode 且不发请求，改为 ASCII 后能继续并立即清空两次输入', async () => {
      const fetchMock = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));
      vi.stubGlobal('fetch', fetchMock);
      request.mockResolvedValue({});
      health.value = { status: '服务在线', version: '3.7.0', needsSetup: true };
      render(<ConnectScreen />);
      const token = document.querySelector<HTMLInputElement>('#token')!;
      const confirmation = document.querySelector<HTMLInputElement>('#tokenConfirm')!;
      fireEvent.input(token, { target: { value: '中文管理员令牌'.repeat(3) } });
      fireEvent.input(confirmation, { target: { value: token.value } });
      fireEvent.submit(document.querySelector('#connect')!);
      await screen.findByRole('alert');
      expect(screen.getByRole('alert').textContent).toContain('可见 ASCII');
      expect(fetchMock).not.toHaveBeenCalled();
      expect(request).not.toHaveBeenCalled();
      expect(session.token).toBe('');
      expect(token.value).toBe('');
      expect(confirmation.value).toBe('');
      const ascii = 'synthetic-setup-token-ASCII-2026';
      fireEvent.input(token, { target: { value: ascii } });
      fireEvent.input(confirmation, { target: { value: ascii } });
      fireEvent.submit(document.querySelector('#connect')!);
      expect(token.value).toBe('');
      expect(confirmation.value).toBe('');
      await waitFor(() => expect(request).toHaveBeenCalledWith('/api/admin/overview'));
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining('/api/setup/admin-token'), expect.objectContaining({
        method: 'POST', body: JSON.stringify({ token: ascii }),
      }));
      expect(session.token).toBe('');
      expect(session.cookieSession).toBe(true);
      expect(health.value.needsSetup).toBe(false);
    });
    it('已有令牌的连接同样拒绝 Unicode，重新填入 ASCII 后可连接', async () => {
      const fetchMock = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));
      vi.stubGlobal('fetch', fetchMock);
      request.mockResolvedValue({});
      render(<ConnectScreen />);
      const token = document.querySelector<HTMLInputElement>('#token')!;
      expect(token.autocomplete).toBe('current' + '-password');
      expect(token.name).toBe('password');
      fireEvent.input(token, { target: { value: '管理员令牌🙂' } });
      fireEvent.submit(document.querySelector('#connect')!);
      await screen.findByRole('alert');
      expect(screen.getByRole('alert').textContent).toContain('可见 ASCII');
      expect(request).not.toHaveBeenCalled();
      expect(session.token).toBe('');
      expect(token.value).toBe('');
      fireEvent.input(token, { target: { value: 'synthetic-login-token' } });
      fireEvent.submit(document.querySelector('#connect')!);
      expect(token.value).toBe('');
      await waitFor(() => expect(request).toHaveBeenCalledWith('/api/admin/overview'));
      expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining('/api/session/login'), expect.objectContaining({
        method: 'POST', credentials: 'same-origin', cache: 'no-store',
      }));
      expect(notify).not.toHaveBeenCalledWith('已连接管理台。', 'success');
      expect(session.token).toBe('');
      expect(session.cookieSession).toBe(true);
    });
    it('通知只写token不回填；冲突保留新输入，保存成功后清空',
      async () => {
        let fail = true;
        request.mockImplementation(async (_path: string,
            options?: RequestInit) => {
            if (options?.method === 'PUT') {
              if (fail) throw new Error('通知版本冲突');
              return {
                ...notification,
                revision: 6
              };
            }
            return {
              ...notification,
              telegram: {
                ...notification.telegram,
                bot_token: 'must-never-be-read'
              }
            };
          });
        render(<NotificationsPage />);
        await screen.findByDisplayValue('-10012');
        const token = document.querySelector<HTMLInputElement>('#notificationToken')!;
        expect(token.value).toBe('');
        const newToken = '123456:abcdefghijklmnopqrstuvwxyz';
        fireEvent.input(token,
          {
            target: {
              value: newToken
            }
          });
        fireEvent.submit(document.querySelector('#notificationForm')!);
        await waitFor(() => expect(document.querySelector('#notificationMessage')?.textContent).toContain('当前输入已保留'));
        expect(token.value).toBe(newToken);
        fail = false;
        fireEvent.submit(document.querySelector('#notificationForm')!);
        await waitFor(() => expect(document.querySelector('#notificationMessage')?.textContent).toContain('新 token 输入已清空'));
        expect(token.value).toBe('');
        const bodies = request.mock.calls.filter(([,
              options]) => options?.method === 'PUT').map(([,
              options]) => JSON.parse(String(options.body)));
        expect(bodies[0].revision).toBe(5);
        expect(bodies[0].telegram.bot_token).toBe(newToken);
        expect(document.body.textContent).not.toContain(newToken);
      });
    it('清除凭据与通知开关联动失败时关闭凭据弹窗并聚焦页面开关', async () => {
      request.mockResolvedValue(notification);
      render(<NotificationsPage />);
      await screen.findByDisplayValue('-10012');
      fireEvent.click(document.querySelector('#notificationCredentialsTrigger')!);
      fireEvent.click(document.querySelector('#notificationClear')!);
      fireEvent.click(document.querySelector('#notificationCredentialsDialog button[type="submit"]')!);
      await waitFor(() => expect(document.activeElement?.id).toBe('notificationEnabled'));
      expect(document.querySelector('#notificationCredentialsDialog')?.hasAttribute('open')).toBe(false);
      expect(document.querySelector('#notificationMessage')?.textContent).toContain('关闭 Telegram');
      expect(request.mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false);
    });
    it('搜索源保存提交服务端revision，冲突保留节点编辑',
      async () => {
        request.mockImplementation(async (path: string,
            options?: RequestInit) => {
            if (options?.method === 'PUT') throw new Error('搜索节点配置已被其他会话修改');
            return path.endsWith('/config') ? {
              version: 1,
              revision: 'a'.repeat(64),
              nodes: [{
                  id: 'source1',
                  name: '合成源',
                  provider: 'html',
                  base: 'https://example.invalid',
                  timeout: 4,
                  enabled: true
                }
              ]
            }
            : {
              enabled_count: 1,
              health: [{
                  node: 'source1',
                  state: 'closed',
                  attempts: 10,
                  success_rate_24h: 0.8,
                  ewma_seconds: 0.45,
                  p95_seconds: 1.25,
                  latency_samples: 12,
                  partial_count: 2,
                  rate_limited_count: 3,
                  http_429_count: 1,
                  redirect_count: 1,
                  last_http_status: 429,
                  last_partial: true,
                  last_rate_limited: true
                }
              ],
              spider_capabilities: [{
                adapter: 'cms_json',
                search: true,
                detail: true,
                home: true,
                home_video: true,
                category: true,
                category_filters: true,
                play_candidate: true,
                play_resolution: false,
                action: false,
                local_search: true
              }, {
                adapter: 'panwebshare',
                search: true,
                detail: true,
                home: false,
                home_video: false,
                category: false,
                category_filters: false,
                play_candidate: true,
                play_resolution: false,
                action: false,
                local_search: false
              }]
            };
          });
        render(<SourcesPage />);
        const name = await screen.findByDisplayValue('合成源');
        fireEvent.click(document.querySelector('#sourceEditor-0Trigger')!);
        fireEvent.input(name,
          {
            target: {
              value: '修改后名称'
            }
          });
        fireEvent.submit(document.querySelector('#sourceForm')!);
        await waitFor(() => expect(document.querySelector('#sourceMessage')?.textContent).toContain('当前输入已保留'));
        expect((name as HTMLInputElement).value).toBe('修改后名称');
        const put = request.mock.calls.find(([,
              options]) => options?.method === 'PUT');
        expect(JSON.parse(String(put?.[1]?.body)).revision).toBe('a'.repeat(64));
        expect(document.querySelector('#healthRows [role="meter"]')).not.toBeNull();
        const healthText = document.querySelector('#healthRows')?.textContent || '';
        expect(healthText).toContain('P95 1.25 秒 · 12 次');
        expect(healthText).toContain('partial 2 · 429 1 · 跳转 1');
        expect(healthText).toContain('限流/验证 3 · 最近 HTTP 429');
        const capabilitiesText = document.querySelector('#spiderCapabilitiesRows')?.textContent || '';
        expect(capabilitiesText).toContain('cms_json');
        expect(capabilitiesText).toContain('首页分类');
        expect(capabilitiesText).toContain('panwebshare');
        expect(capabilitiesText).toContain('不解析分享页或媒体直链');
        expect(document.querySelector('#sidecarStatus')).toBeNull();
        expect(document.querySelector('#freshnessStatus')).toBeNull();
      });
    it('Spider 只显示已审核 DSL 规则，并将规则引用写入配置', async () => {
      let saved: Record<string, unknown> | undefined;
      const sourceNode = {
        id: 'spider_source',
        name: '合成 Spider',
        provider: 'spider',
        spider: 'panwebshare',
        base: 'https://example.invalid',
        timeout: 4,
        enabled: true,
        path: '/index.php/vod/search.html'
      };
      request.mockImplementation(async (path: string, options?: RequestInit) => {
        if (options?.method === 'PUT') {
          saved = JSON.parse(String(options.body));
          return {};
        }
        if (path.endsWith('/config')) {
          return { version: 1, revision: 'c'.repeat(64), nodes: [sourceNode] };
        }
        return {
          spiders: ['panwebshare', 'panwebshare_hj', 'cms_json', 'cms_xml', 'dsl_html'],
          spider_rules: [{ name: 'reviewed_cards', version: 2, adapter: 'dsl_html' }],
          health: []
        };
      });
      render(<SourcesPage />);
      const adapter = await screen.findByLabelText('Spider 适配器') as HTMLSelectElement;
      expect([...adapter.options].map(option => option.value)).toContain('panwebshare_hj');
      expect([...adapter.options].map(option => option.value)).toContain('dsl_html');
      fireEvent.change(adapter, { target: { value: 'dsl_html' } });
      const rule = await screen.findByLabelText('已审核的 HTML 规则') as HTMLSelectElement;
      expect(rule.value).toBe('reviewed_cards@2');
      fireEvent.submit(document.querySelector('#sourceForm')!);
      await waitFor(() => expect(saved).toBeDefined());
      const serialized = (saved?.nodes as Array<Record<string, unknown>>)[0];
      expect(serialized.spider).toBe('dsl_html');
      expect(serialized.spider_rule).toBe('reviewed_cards');
      expect(serialized.spider_rule_version).toBe(2);
    });
    it('静态规则清单为空时不提供不可用的 DSL Spider 选项', async () => {
      request.mockImplementation(async (path: string) => path.endsWith('/config')
        ? {
          version: 1,
          revision: 'd'.repeat(64),
          nodes: [{
            id: 'spider_source',
            name: '合成 Spider',
            provider: 'spider',
            spider: 'panwebshare',
            base: 'https://example.invalid',
            timeout: 4,
            enabled: true
          }]
        }
        : {
          spiders: ['panwebshare', 'panwebshare_hj', 'cms_json', 'cms_xml', 'dsl_html'],
          spider_rules: [],
          health: []
        });
      render(<SourcesPage />);
      const adapter = await screen.findByLabelText('Spider 适配器') as HTMLSelectElement;
      expect([...adapter.options].map(option => option.value)).toContain('panwebshare_hj');
      expect([...adapter.options].map(option => option.value)).not.toContain('dsl_html');
    });
    it('搜索源页渲染聚合引擎活性与自动保鲜明细',
      async () => {
        request.mockImplementation(async (path: string) => {
            if (path.endsWith('/config')) return {
              version: 1,
              revision: 'b'.repeat(64),
              nodes: [{
                  id: 'pansou_local',
                  name: 'PanSou 聚合',
                  provider: 'pansou',
                  base: 'http://127.0.0.1:8888',
                  timeout: 4,
                  enabled: true
                }
              ]
            };
            return {
              enabled_count: 1,
              generation: 2,
              health: [],
              sidecars: [{
                  node: 'pansou_local',
                  name: 'PanSou 聚合',
                  provider: 'pansou',
                  reachable: true,
                  status: 'ok',
                  plugin_total: 15,
                  active_plugins: 14,
                  failing_plugins: 1,
                  zero_yield_plugins: 2,
                  plugins: ['wanou', 'xiaokupan'],
                  failing_names: ['labi'],
                  channel_total: 10,
                  ok_channels: 8,
                  zero_yield_channels: 2,
                  tg_reachable: true
                }
              ],
              freshness: {
                version: 1,
                updated_at: '2026-11-29T01:00:00+08:00',
                status: 'probed',
                summary: {
                  probed_sites: 7,
                  alive_html_nodes: 6,
                  failed_sites: 1,
                  preserved_on_failure: false
                },
                sites: [{
                    id: 'kuaiying',
                    name: '快映•4K',
                    status: 'alive',
                    latency_ms: 340,
                    redirected: true,
                    detail_count: 4,
                    quark_links: 2,
                    reason: 'ok'
                  }
                ]
              }
            };
          });
        render(<SourcesPage />);
        await screen.findByText(/聚合引擎与插件活性/);
        expect(document.querySelector('#sidecarRows [role="meter"]')?.getAttribute('aria-valuenow')).toBe('14');
        expect(document.querySelector('#freshnessStatus')?.textContent).toContain('快映•4K');
        expect(document.querySelector('#freshnessStatus')?.textContent).toContain('已巡检，未改配置');
        expect(document.querySelector('#freshnessRows')?.textContent).toContain('跟随跳转');
      });
  });
describe('影院隔离和任务恢复',
  () => {
    it('只允许同源play并保留反代前缀',
      () => {
        expect(safeCinemaPlayUrl('/play?cat=fixture',
            '/services/vod')).toBe('/services/vod/play?cat=fixture');
        expect(safeCinemaPlayUrl('/services/vod/play?t=fixture',
            '/services/vod')).toBe('/services/vod/play?t=fixture');
        expect(safeCinemaPlayUrl('/play?t=A%20B&web=1', '/services/vod')).toBe('/services/vod/play?t=A%20B&web=1');
        expect(safeCinemaPlayUrl('/services/vod/play?web=1&t=A%20B', '/services/vod')).toBe('/services/vod/play?web=1&t=A%20B');
        expect(safeCinemaPlayUrl('https://outside.invalid/play')).toBeNull();
        expect(safeCinemaPlayUrl('/api/admin/overview')).toBeNull();
        expect(safeCinemaPlayUrl('javascript:alert(1)')).toBeNull();
      });
    it('海报降级、查源中锁定季号，查源完成后切季清播放器和旧季片源',
      async () => {
        let resolveSources: ((value: unknown) => void) | undefined;
        request.mockImplementation(async (path: string,
            options?: RequestInit) => {
            if (path.endsWith('/discovery')) return {
              saved: [item],
              watching: [],
              trending: []
            };
            if (path.endsWith('/catalogue')) return catalogue(JSON.parse(String(options?.body)).season || 1);
            if (path.endsWith('/sources')) return new Promise(resolve => {
                resolveSources = resolve;
              });
            return {
            };
          });
        render(<CinemaPage />);
        const workRow = await screen.findByRole('button',
          {
            name: /测试剧集/
          });
        expect(workRow.classList.contains('cinema-item')).toBe(true);
        const libraryPoster = workRow.querySelector('img');
        expect(libraryPoster?.getAttribute('src')).toBe(item.poster);
        expect(libraryPoster?.getAttribute('loading')).toBe('lazy');
        expect(libraryPoster?.getAttribute('decoding')).toBe('async');
        expect(libraryPoster?.getAttribute('referrerpolicy')).toBe('no-referrer');
        fireEvent.click(workRow);
        await screen.findByRole('button',
          {
            name: '第 2 集 第二集'
          });
        const posterImg = document.querySelector('#cinemaPoster img');
        expect(posterImg?.getAttribute('src')).toBe(item.poster);
        fireEvent.error(posterImg!);
        await waitFor(() => expect(document.querySelector('#cinemaPoster .cinema-poster-placeholder')).not.toBeNull());
        fireEvent.click(document.querySelector('#cinemaSourcesButton')!);
        await waitFor(() => expect(resolveSources).toBeDefined());
        const season = document.querySelector<HTMLSelectElement>('#cinemaSeason')!;
        expect(season.disabled).toBe(true);
        resolveSources?.({ candidates: [source] });
        await waitFor(() => expect(season.disabled).toBe(false));
        expect(document.querySelector('#cinemaSources')?.textContent).toContain(source.name);
        fireEvent.change(season, { target: { value: '2' } });
        await waitFor(() => expect(season.disabled).toBe(false));
        expect(season.value).toBe('2');
        expect(document.querySelector('#cinemaSources')?.textContent).not.toContain(source.name);
        expect(document.querySelector('#cinemaPlayer')?.getAttribute('src')).toBeNull();
      });
    it('离页只挂一次后台提示；回页恢复完整作品和任务，登出不复活',
      async () => {
        request.mockImplementation(async (path: string) => {
            if (path.endsWith('/discovery')) return {
              saved: [item],
              watching: [],
              trending: []
            };
            if (path.startsWith('/api/admin/cinema/search?')) return {
              data: [item],
              meta: {
                original_query: '测试错误词',
                corrected_query: '测试剧集',
                correction_source: 'ai',
                reason: 'AI 纠错'
              }
            };
            if (path.startsWith('/api/admin/cinema/raw-search?')) return {
              query: '直搜关键词',
              total: 1,
              partial: false,
              items: [{
                name: '单身即地狱 4K合集',
                share_url: 'https://pan.quark.cn/s/raw123',
                sources: ['pansou_local'],
                quality: { level: '4k', label: '4K 标注·待实测' }
              }]
            };
            if (path.endsWith('/catalogue')) return catalogue();
            if (path.endsWith('/sources')) return {
              candidates: [{ ...source, ai_reason: '五季合集 4K DV' }]
            };
            if (path.endsWith('/add')) return {
              job: 'synthetic-job',
              msg: '已排队'
            };
            if (path.includes('/job?')) return {
              state: 'running',
              message: '正在保存'
            };
            return {
            };
          });
        const first = render(<CinemaPage />);
        await screen.findByRole('button', { name: /测试剧集/ });
        await act(async () => { await visitCinema({ section: 'today', search: true }); });
        const kwInput = document.querySelector<HTMLInputElement>('#cinemaKeyword')!;
        fireEvent.input(kwInput, { target: { value: '单身既地狱' } });
        fireEvent.click(document.querySelector('#cinemaSmartSearch')!);
        await waitFor(() => expect(document.querySelector('#cinemaCorrectionNotice')?.textContent).toContain('AI 智能纠错'));
        fireEvent.click(document.querySelector('#cinemaRawSearch')!);
        await waitFor(() => expect(document.querySelector('#cinemaRawResults')?.textContent).toContain('单身即地狱 4K合集'));
        fireEvent.click(document.querySelector('#cinemaClearSearch')!);
        await screen.findByRole('button', { name: /测试剧集/ });
        fireEvent.click(await screen.findByRole('button',
            {
              name: /测试剧集/
            }));
        await screen.findByRole('button',
          {
            name: '第 2 集 第二集'
          });
        fireEvent.click(document.querySelector('#cinemaSourcesButton')!);
        await waitFor(() => expect(document.querySelector('#cinemaSources')?.textContent).toContain('五季合集 4K DV'));
        fireEvent.click(await screen.findByRole('button',
            {
              name: '点播此源'
            }));
        await screen.findByText('正在保存');
        first.unmount();
        expect(backgroundJob.value?.job.id).toBe('synthetic-job');
        const restored = render(<CinemaPage />);
        await screen.findByText('正在保存');
        expect(document.querySelector('#cinemaWork')).not.toBeNull();
        expect(backgroundJob.value).toBeNull();
        session.disconnect();
        restored.unmount();
        expect(backgroundJob.value).toBeNull();
      });
    it('按 / 快速聚焦搜索框且不干扰输入框或弹窗',
      async () => {
        request.mockImplementation(async (path: string) => {
            if (path.endsWith('/discovery')) return {
              saved: [item],
              watching: [],
              trending: []
            };
            return {};
          });
        render(<CinemaPage />);
        await screen.findByRole('button', { name: /测试剧集/ });
        const kw = document.querySelector<HTMLInputElement>('#cinemaKeyword')!;
        expect(document.activeElement).not.toBe(kw);
        fireEvent.keyDown(document.body, { key: '/' });
        expect(document.activeElement).toBe(kw);
        const other = document.createElement('input');
        document.body.appendChild(other);
        other.focus();
        fireEvent.keyDown(other, { key: '/' });
        expect(document.activeElement).toBe(other);
        other.remove();
        const dlg = document.createElement('dialog');
        dlg.setAttribute('open', '');
        document.body.appendChild(dlg);
        document.body.focus();
        fireEvent.keyDown(document.body, { key: '/' });
        expect(document.activeElement).not.toBe(kw);
        dlg.remove();
      });
  });
