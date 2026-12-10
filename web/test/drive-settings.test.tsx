import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/preact';
import { DriveSettingsSection } from '../src/pages/settings/DriveSettingsSection';

const { request, confirm } = vi.hoisted(() => ({ request: vi.fn(), confirm: vi.fn() }));
vi.mock('../src/core/http', () => ({ api: request }));
vi.mock('../src/state/dialog', () => ({ confirmDialog: confirm, cancelDialogs: vi.fn() }));
vi.mock('../src/pages/settings/DrivePluginSection', () => ({
  DrivePluginSection: ({ onChanged }: { onChanged: () => void }) => <button onClick={onChanged}>合成驱动已变更</button>,
}));
const fixture = (revision = 2) => ({
  revision,
  drives: [{
    id: 'baidu', name: '百度网盘', enabled: false,
    values: { account_id: 'fixture-owner', root_id: '/点播' },
    secrets: { cookie: true },
    fields: [
      { key: 'account_id', label: '账号 ID', secret: false, help: '稳定账号。' },
      { key: 'root_id', label: '点播目录', secret: false, help: '已有目录。' },
      { key: 'cookie', label: '网页登录 Cookie', secret: true, help: '只写凭据。' },
    ],
  }],
});
beforeEach(() => {
  request.mockReset();
  confirm.mockReset();
});
describe('独立网盘配置', () => {
  it('不回填凭据，保存立即清空密码输入并携带读取版本', async () => {
    let release!: (value: unknown) => void;
    request.mockImplementation(async (_path: string, options?: RequestInit) => {
      if (options?.method === 'PUT') return new Promise(resolve => { release = resolve; });
      return fixture();
    });
    render(<DriveSettingsSection />);
    fireEvent.click(await screen.findByText('百度网盘'));
    const credential = document.querySelector<HTMLInputElement>('#drive-baidu-cookie')!;
    expect(credential.value).toBe('');
    fireEvent.input(credential, { target: { value: 'synthetic-cookie-only' } });
    fireEvent.submit(document.querySelector('#drive-baidu-form')!);
    await waitFor(() => expect(credential.value).toBe(''));
    const call = request.mock.calls.find(([, options]) => options?.method === 'PUT');
    const body = JSON.parse(String(call?.[1]?.body));
    expect(body.revision).toBe(2);
    expect(body.values.cookie).toBe('synthetic-cookie-only');
    expect(localStorage.length).toBe(0);
    release(fixture(3));
    await screen.findByText('配置已保存。可执行只读检测；本次保存没有转存或删除文件。');
  });

  it('409保留非凭据输入与原版本，关闭重开不丢草稿', async () => {
    request.mockImplementation(async (_path: string, options?: RequestInit) => {
      if (options?.method === 'PUT') throw new Error('版本冲突');
      return fixture();
    });
    render(<DriveSettingsSection />);
    fireEvent.click(await screen.findByText('百度网盘'));
    const owner = document.querySelector<HTMLInputElement>('#drive-baidu-account_id')!;
    fireEvent.input(owner, { target: { value: 'new-fixture-owner' } });
    fireEvent.submit(document.querySelector('#drive-baidu-form')!);
    await screen.findByText(/非凭据输入已保留/);
    expect(owner.value).toBe('new-fixture-owner');
    fireEvent.click(document.querySelector('#drive-baiduClose')!);
    fireEvent.click(document.querySelector('#drive-baiduTrigger')!);
    expect(owner.value).toBe('new-fixture-owner');
    expect(JSON.parse(String(request.mock.calls.find(([, options]) => options?.method === 'PUT')?.[1]?.body)).revision).toBe(2);
  });

  it('有草稿时取消重新读取不会覆盖本地配置', async () => {
    request.mockResolvedValue(fixture());
    confirm.mockResolvedValue(false);
    render(<DriveSettingsSection />);
    fireEvent.click(await screen.findByText('百度网盘'));
    const owner = document.querySelector<HTMLInputElement>('#drive-baidu-account_id')!;
    fireEvent.input(owner, { target: { value: 'draft-fixture-owner' } });
    await waitFor(() => expect(document.querySelector('#drive-baidu-form')?.textContent).toContain('有未保存'));
    fireEvent.click(screen.getByText('重新读取网盘配置'));
    await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
    expect(owner.value).toBe('draft-fixture-owner');
    expect(request.mock.calls.filter(([path, options]) => path === '/api/admin/drives' && !options?.method)).toHaveLength(1);
  });

  it('冲突后显式读取新版本保留草稿，人工合并后用新 revision 保存', async () => {
    let reads = 0;
    let writes = 0;
    const remote = fixture(5);
    remote.drives[0].values.account_id = 'server-owner';
    remote.drives[0].values.root_id = '/服务器目录';
    request.mockImplementation(async (_path: string, options?: RequestInit) => {
      if (options?.method === 'PUT') {
        writes++;
        if (writes === 1) throw Object.assign(new Error('版本冲突'), { status: 409 });
        const next = fixture(6);
        next.drives[0].values = JSON.parse(String(options.body)).values;
        return next;
      }
      return ++reads === 1 ? fixture() : remote;
    });
    render(<DriveSettingsSection />);
    fireEvent.click(await screen.findByText('百度网盘'));
    const owner = document.querySelector<HTMLInputElement>('#drive-baidu-account_id')!;
    fireEvent.input(owner, { target: { value: 'my-draft-owner' } });
    fireEvent.submit(document.querySelector('#drive-baidu-form')!);
    const latest = await screen.findByText('读取最新配置并保留草稿');
    expect(screen.getByText('保存百度网盘配置').hasAttribute('disabled')).toBe(true);
    fireEvent.click(latest);
    await screen.findByText(/已读取最新版本 5/);
    expect(owner.value).toBe('my-draft-owner');
    expect(screen.getByText('服务器当前值：server-owner')).toBeTruthy();
    expect(screen.getByText('服务器当前值：/服务器目录')).toBeTruthy();
    expect(writes).toBe(1);
    fireEvent.input(owner, { target: { value: 'manually-merged-owner' } });
    fireEvent.submit(document.querySelector('#drive-baidu-form')!);
    await screen.findByText('配置已保存。可执行只读检测；本次保存没有转存或删除文件。');
    const bodies = request.mock.calls.filter(([, options]) => options?.method === 'PUT')
      .map(([, options]) => JSON.parse(String(options.body)));
    expect(bodies.map(body => body.revision)).toEqual([2, 5]);
    expect(bodies[1].values.account_id).toBe('manually-merged-owner');
  });

  it('保存和父级驱动刷新共用同步门禁，不中止在途保存或重复提交', async () => {
    let release!: (value: unknown) => void;
    request.mockImplementation(async (_path: string, options?: RequestInit) => {
      if (options?.method === 'PUT') return new Promise(resolve => { release = resolve; });
      return fixture();
    });
    render(<DriveSettingsSection />);
    fireEvent.click(await screen.findByText('百度网盘'));
    const owner = document.querySelector<HTMLInputElement>('#drive-baidu-account_id')!;
    fireEvent.input(owner, { target: { value: 'pending-owner' } });
    const form = document.querySelector('#drive-baidu-form')!;
    fireEvent.submit(form);
    fireEvent.submit(form);
    fireEvent.click(screen.getByText('合成驱动已变更'));
    await screen.findByText('网盘配置操作仍在进行，请等待结果后重新读取。');
    expect(request.mock.calls.filter(([, options]) => options?.method === 'PUT')).toHaveLength(1);
    expect(request.mock.calls.filter(([path, options]) => path === '/api/admin/drives' && !options?.method)).toHaveLength(1);
    expect(document.querySelector('#drive-baidu-account_id')).toBe(owner);
    const next = fixture(3);
    next.drives[0].values.account_id = 'pending-owner';
    release(next);
    await screen.findByText('配置已保存。可执行只读检测；本次保存没有转存或删除文件。');
    expect(owner.value).toBe('pending-owner');
  });

  it('等待重读确认时再次点击只显示一个确认框，取消保留草稿', async () => {
    let decide!: (value: boolean) => void;
    request.mockResolvedValue(fixture());
    confirm.mockImplementation(() => new Promise(resolve => { decide = resolve; }));
    render(<DriveSettingsSection />);
    fireEvent.click(await screen.findByText('百度网盘'));
    const owner = document.querySelector<HTMLInputElement>('#drive-baidu-account_id')!;
    fireEvent.input(owner, { target: { value: 'kept-owner' } });
    await screen.findByText('有未保存的修改');
    const reload = screen.getByText('重新读取网盘配置');
    fireEvent.click(reload);
    fireEvent.click(reload);
    expect(confirm).toHaveBeenCalledOnce();
    decide(false);
    await waitFor(() => expect(reload.hasAttribute('disabled')).toBe(false));
    expect(owner.value).toBe('kept-owner');
    expect(request.mock.calls.filter(([path, options]) => path === '/api/admin/drives' && !options?.method)).toHaveLength(1);
  });


  it('另一行重读不升级旧草稿的 revision，先冲突再显式核对远程变更', async () => {
    const makeRows = (revision: number, root = '/original-root') => {
      const doc = fixture(revision);
      const other = structuredClone(doc.drives[0]);
      other.id = 'cloud189';
      other.name = '天翼网盘';
      other.values = { account_id: 'original-owner', root_id: root };
      doc.drives.push(other);
      return doc;
    };
    const initial = makeRows(2);
    const remote = makeRows(3, '/remote-changed-root');
    let reads = 0;
    const sent: Array<{ path: string; body: { revision: number; values: Record<string, string> } }> = [];
    request.mockImplementation(async (path: string, options?: RequestInit) => {
      if (options?.method === 'PUT') {
        const body = JSON.parse(String(options.body));
        sent.push({ path, body });
        if (path.endsWith('/baidu') || body.revision !== 3) {
          throw Object.assign(new Error('版本冲突'), { status: 409 });
        }
        const saved = makeRows(4, body.values.root_id);
        saved.drives[1].values = body.values;
        return saved;
      }
      return ++reads === 1 ? initial : remote;
    });
    render(<DriveSettingsSection />);
    fireEvent.click(await screen.findByText('天翼网盘'));
    const owner = document.querySelector<HTMLInputElement>('#drive-cloud189-account_id')!;
    fireEvent.input(owner, { target: { value: 'local-owner-draft' } });
    fireEvent.click(document.querySelector('#drive-cloud189Close')!);
    fireEvent.click(document.querySelector('#drive-baiduTrigger')!);
    fireEvent.input(document.querySelector('#drive-baidu-account_id')!, { target: { value: 'local-baidu' } });
    fireEvent.submit(document.querySelector('#drive-baidu-form')!);
    fireEvent.click(await screen.findByText('读取最新配置并保留草稿'));
    await screen.findByText(/已读取最新版本 3/);
    fireEvent.click(document.querySelector('#drive-baiduClose')!);
    fireEvent.click(document.querySelector('#drive-cloud189Trigger')!);
    expect(owner.value).toBe('local-owner-draft');
    const root = document.querySelector<HTMLInputElement>('#drive-cloud189-root_id')!;
    expect(root.value).toBe('/original-root');
    fireEvent.submit(document.querySelector('#drive-cloud189-form')!);
    fireEvent.click(await screen.findByText('读取最新配置并保留草稿'));
    await waitFor(() => expect(document.querySelector('#drive-cloud189-message')?.textContent).toContain('已读取最新版本 3'));
    expect(owner.value).toBe('local-owner-draft');
    expect(screen.getByText('服务器当前值：/remote-changed-root')).toBeTruthy();
    expect(sent.map(item => item.body.revision)).toEqual([2, 2]);
    fireEvent.input(root, { target: { value: '/remote-changed-root' } });
    fireEvent.submit(document.querySelector('#drive-cloud189-form')!);
    await screen.findByText('配置已保存。可执行只读检测；本次保存没有转存或删除文件。');
    expect(sent.map(item => item.body.revision)).toEqual([2, 2, 3]);
    expect(sent[2].body.values).toEqual({
      account_id: 'local-owner-draft', root_id: '/remote-changed-root',
    });
  });

});
