import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/preact';
import { DriveSettingsSection } from '../src/pages/settings/DriveSettingsSection';
import { dirtyRegistry } from '../src/state/dirty';

const { request, confirm } = vi.hoisted(() => ({ request: vi.fn(), confirm: vi.fn() }));
vi.mock('../src/core/http', () => ({ api: request }));
vi.mock('../src/state/dialog', () => ({ confirmDialog: confirm, cancelDialogs: vi.fn() }));

const account = (enabled = true) => ({
  revision: 2,
  drives: [{
    id: 'baidu', name: '百度网盘', enabled,
    values: {
      account_id: 'fixture-owner', root_id: '/点播',
      write_mount: '/fixture-write', write_root: '/fixture-write/点播',
      play_mount: '/fixture-play', play_root: '/fixture-play/点播', custom_scope: 'fixture-scope',
    },
    secrets: { cookie: true },
    fields: [
      { key: 'account_id', label: '账号 ID', secret: false, help: '登录账户的稳定 ID。' },
      { key: 'root_id', label: '网盘内点播路径', secret: false, help: '原生绝对路径。' },
      { key: 'write_mount', label: '写入挂载', secret: false, help: '独立写挂载。' },
      { key: 'write_root', label: '写入点播路径', secret: false, help: '原生目录对应的写路径。' },
      { key: 'play_mount', label: '播放挂载', secret: false, help: '播放器挂载。' },
      { key: 'play_root', label: '播放点播路径', secret: false, help: '原生目录对应的播放路径。' },
      { key: 'cookie', label: '网页登录 Cookie', secret: true, help: '只写凭据，留空保留。' },
      { key: 'custom_scope', label: '扩展范围', secret: false, help: '外部驱动的额外参数。' },
    ],
  }],
});
const plugins = (state: 'active' | 'draining' | 'unloaded' = 'active', busy = false) => ({
  revision: 4,
  plugins: [{
    id: 'baidu', name: '百度网盘', version: '3.7.0', origin: 'builtin', state, busy,
    capabilities: ['inspect', 'save', 'playback'],
  }],
  candidates: [], errors: [],
});
const puts = () => request.mock.calls.filter(([, options]) => options?.method === 'PUT');
function form() { return within(document.getElementById('drive-baidu-form')!); }
async function openAccount() {
  await waitFor(() => expect(document.getElementById('drive-baiduTrigger')).toBeTruthy());
  fireEvent.click(document.getElementById('drive-baiduTrigger')!);
}
function installFixture(enabled = true) {
  request.mockImplementation(async (path: string) => path === '/api/admin/drive-plugins' ? plugins() : account(enabled));
}
beforeEach(() => {
  request.mockReset();
  confirm.mockReset();
  confirm.mockResolvedValue(true);
  dirtyRegistry.clear();
});

describe('网盘账号工作流', () => {
  it('账号先于默认折叠的高级维护，字段分组不丢扩展字段和草稿', async () => {
    installFixture(false);
    render(<DriveSettingsSection />);
    await openAccount();
    const accounts = document.getElementById('driveAccounts')!;
    const maintenance = document.getElementById('drivePluginMaintenance') as HTMLDetailsElement;
    expect(maintenance.open).toBe(false);
    expect(accounts.compareDocumentPosition(maintenance) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(form().getByText('账号与凭据')).toBeTruthy();
    expect(form().getByText('原生点播目录')).toBeTruthy();
    expect(form().getByText('OpenList 写入映射')).toBeTruthy();
    expect(form().getByText('OpenList 播放映射')).toBeTruthy();
    expect(form().getByText('其他接入参数')).toBeTruthy();
    expect(form().getByText(/不要填写数字 fs_id/)).toBeTruthy();
    const extra = document.getElementById('drive-baidu-custom_scope') as HTMLInputElement;
    expect(extra.value).toBe('fixture-scope');
    expect(extra.getAttribute('aria-describedby')).toBe('drive-baidu-custom_scope-help');
    expect(document.getElementById('drive-baidu-custom_scope-help')?.textContent).toBe('外部驱动的额外参数。');
    fireEvent.input(extra, { target: { value: 'retained-draft' } });
    await waitFor(() => expect(dirtyRegistry.isDirty('configuration')).toBe(true));
    fireEvent.click(document.getElementById('drive-baiduClose')!);
    expect(document.getElementById('drive-baiduTrigger')?.textContent).toContain('草稿待保存');
    await openAccount();
    expect(extra.value).toBe('retained-draft');
    expect(puts()).toHaveLength(0);
    expect(form().getByText('请先保存修改，再进行只读检测。')).toBeTruthy();
  });

  it('账号和驱动之间仅切换一个弹窗，双门禁状态明确且不写入', async () => {
    request.mockImplementation(async (path: string) => path === '/api/admin/drive-plugins' ? plugins('draining') : account());
    render(<DriveSettingsSection />);
    await openAccount();
    await waitFor(() => expect(document.getElementById('drive-baiduTrigger')?.textContent).toContain('驱动已停止接单'));
    expect(form().getByRole('button', { name: '只读检测' }).hasAttribute('disabled')).toBe(true);
    expect(form().getByText(/驱动尚未接收新操作/)).toBeTruthy();
    fireEvent.click(form().getByRole('button', { name: '查看百度网盘驱动状态' }));
    await waitFor(() => expect(document.querySelectorAll('dialog[open]')).toHaveLength(1));
    await waitFor(() => expect(document.getElementById('drive-plugin-baiduDialog')?.hasAttribute('open')).toBe(true));
    expect((document.getElementById('drivePluginMaintenance') as HTMLDetailsElement).open).toBe(true);
    const plugin = within(document.getElementById('drive-plugin-baiduDialog')!);
    expect(plugin.getByText(/不会启用网盘账号/)).toBeTruthy();
    fireEvent.click(plugin.getByRole('button', { name: '配置百度网盘账号' }));
    await waitFor(() => expect(document.getElementById('drive-baiduDialog')?.hasAttribute('open')).toBe(true));
    expect(document.querySelectorAll('dialog[open]')).toHaveLength(1);
    expect(puts()).toHaveLength(0);
    expect(request.mock.calls.every(([, options]) => !options?.method)).toBe(true);
  });

  it('只显示实际检测结果，修改或重读账号后取消旧验证', async () => {
    let testResult = { ok: true, detail: '合成账号与原生目录核验通过。' };
    request.mockImplementation(async (path: string) => path.endsWith('/test') ? testResult
      : path === '/api/admin/drive-plugins' ? plugins() : account());
    render(<DriveSettingsSection />);
    await openAccount();
    await waitFor(() => expect(form().getByRole('button', { name: '只读检测' }).hasAttribute('disabled')).toBe(false));
    expect(document.getElementById('drive-baiduTrigger')?.textContent).toContain('尚未检测');
    fireEvent.click(form().getByRole('button', { name: '只读检测' }));
    await screen.findByText('合成账号与原生目录核验通过。');
    expect(document.getElementById('drive-baiduTrigger')?.textContent).toContain('最近只读检测通过');
    const owner = document.getElementById('drive-baidu-account_id') as HTMLInputElement;
    fireEvent.input(owner, { target: { value: 'new-owner' } });
    expect(document.getElementById('drive-baiduTrigger')?.textContent).not.toContain('最近只读检测通过');
    expect(screen.queryByText('合成账号与原生目录核验通过。')).toBeNull();
    expect(form().getByRole('button', { name: '只读检测' }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(document.getElementById('drive-baiduClose')!);
    fireEvent.click(screen.getByRole('button', { name: '重新读取网盘配置' }));
    await waitFor(() => expect(document.getElementById('drive-baiduTrigger')?.textContent).toContain('尚未检测'));
    await openAccount();
    testResult = { ok: false, detail: '合成目录不存在，请核对原生路径。' };
    fireEvent.click(form().getByRole('button', { name: '只读检测' }));
    await screen.findByText('合成目录不存在，请核对原生路径。');
    expect(document.getElementById('drive-baiduTrigger')?.textContent).toContain('最近只读检测未通过');
    expect(document.getElementById('drive-baidu-message')?.compareDocumentPosition(document.getElementById('drive-baidu-account_id')!)! & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('等待检测时保护配置页离开，失败后在账号行与顶部保留恢复线索', async () => {
    let reject!: (reason: Error) => void;
    request.mockImplementation(async (path: string) => path.endsWith('/test') ? new Promise((_resolve, fail) => { reject = fail; })
      : path === '/api/admin/drive-plugins' ? plugins() : account());
    render(<DriveSettingsSection />);
    await openAccount();
    await waitFor(() => expect(form().getByRole('button', { name: '只读检测' }).hasAttribute('disabled')).toBe(false));
    fireEvent.click(form().getByRole('button', { name: '只读检测' }));
    await waitFor(() => expect(document.getElementById('drive-baiduTrigger')?.textContent).toContain('正在只读检测'));
    expect(dirtyRegistry.isDirty('configuration')).toBe(true);
    fireEvent.click(document.getElementById('drive-baiduClose')!);
    await act(async () => { reject(new Error('合成账号读取失败，请重新检测。')); });
    await waitFor(() => expect(document.getElementById('drive-baiduTrigger')?.textContent).toContain('操作未完成'));
    expect(dirtyRegistry.isDirty('configuration')).toBe(false);
    await openAccount();
    expect(form().getByText('合成账号读取失败，请重新检测。')).toBeTruthy();
    expect(puts()).toHaveLength(0);
  });

  it('驱动操作中和冲突待核对都保护配置页，折叠维护不会丢操作对象', async () => {
    let reject!: (reason: Error) => void;
    request.mockImplementation(async (path: string, options?: RequestInit) => options?.method === 'PUT'
      ? new Promise((_resolve, fail) => { reject = fail; })
      : path === '/api/admin/drive-plugins' ? plugins('unloaded') : account());
    render(<DriveSettingsSection />);
    await waitFor(() => expect(document.getElementById('drive-plugin-baiduTrigger')).toBeTruthy());
    fireEvent.click(screen.getByText('高级：网盘驱动维护'));
    fireEvent.click(document.getElementById('drive-plugin-baiduTrigger')!);
    const plugin = within(document.getElementById('drive-plugin-baiduDialog')!);
    fireEvent.click(plugin.getByRole('button', { name: '加载驱动' }));
    await waitFor(() => expect(puts()).toHaveLength(1));
    expect(dirtyRegistry.isDirty('configuration')).toBe(true);
    fireEvent.click(document.getElementById('drive-plugin-baiduClose')!);
    await act(async () => { reject(Object.assign(new Error('合成驱动版本冲突'), { status: 409 })); });
    await waitFor(() => expect(document.getElementById('drivePluginMaintenance')?.textContent).toContain('操作待核对'));
    expect(dirtyRegistry.isDirty('configuration')).toBe(true);
    const maintenance = document.getElementById('drivePluginMaintenance') as HTMLDetailsElement;
    maintenance.open = false;
    expect(dirtyRegistry.isDirty('configuration')).toBe(true);
    maintenance.open = true;
    fireEvent.click(document.getElementById('drive-plugin-baiduTrigger')!);
    expect(plugin.getByText(/当前清单与操作对象已保留/)).toBeTruthy();
    expect(plugin.getByRole('button', { name: '加载驱动' }).hasAttribute('disabled')).toBe(true);
    expect(JSON.parse(String(puts()[0]?.[1]?.body))).toEqual({ revision: 4, action: 'load' });
  });

  it('另一网盘保存带回新文档时，未编辑账号不沿用旧检测成功提示', async () => {
    const document = account();
    const second = structuredClone(document.drives[0]);
    second.id = 'cloud189';
    second.name = '天翼云盘';
    document.drives.push(second);
    const pluginDocument = plugins();
    const secondPlugin = structuredClone(pluginDocument.plugins[0]);
    secondPlugin.id = 'cloud189';
    secondPlugin.name = '天翼云盘';
    pluginDocument.plugins.push(secondPlugin);
    request.mockImplementation(async (path: string, options?: RequestInit) => {
      if (path.endsWith('/test')) return { ok: true, detail: '原配置检测成功。' };
      if (options?.method === 'PUT') {
        const next = structuredClone(document);
        next.revision = 3;
        next.drives[1].values = JSON.parse(String(options.body)).values;
        return next;
      }
      return path === '/api/admin/drive-plugins' ? pluginDocument : document;
    });
    render(<DriveSettingsSection />);
    await openAccount();
    await waitFor(() => expect(form().getByRole('button', { name: '只读检测' }).hasAttribute('disabled')).toBe(false));
    fireEvent.click(form().getByRole('button', { name: '只读检测' }));
    await screen.findByText('原配置检测成功。');
    fireEvent.click(globalThis.document.getElementById('drive-baiduClose')!);
    fireEvent.click(globalThis.document.getElementById('drive-cloud189Trigger')!);
    fireEvent.input(globalThis.document.getElementById('drive-cloud189-account_id')!, { target: { value: 'other-updated-owner' } });
    fireEvent.submit(globalThis.document.getElementById('drive-cloud189-form')!);
    await waitFor(() => expect(globalThis.document.getElementById('drive-cloud189-message')?.textContent).toContain('配置已保存'));
    await waitFor(() => expect(screen.queryByText('原配置检测成功。')).toBeNull());
    expect(globalThis.document.getElementById('drive-baiduTrigger')?.textContent).toContain('尚未检测');
    expect(globalThis.document.getElementById('drive-cloud189-message')?.textContent).toContain('配置已保存');
    expect(puts()).toHaveLength(1);
    expect(JSON.parse(String(puts()[0]?.[1]?.body)).revision).toBe(2);
  });
});
