import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/preact';
import { DriveSettingsSection } from '../src/pages/settings/DriveSettingsSection';

const { request, confirm } = vi.hoisted(() => ({ request: vi.fn(), confirm: vi.fn() }));
vi.mock('../src/core/http', () => ({ api: request }));
vi.mock('../src/state/dialog', () => ({ confirmDialog: confirm, cancelDialogs: vi.fn() }));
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
});
