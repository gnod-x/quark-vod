import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/preact';
import { DrivePluginSection } from '../src/pages/settings/DrivePluginSection';

const { request, confirm } = vi.hoisted(() => ({ request: vi.fn(), confirm: vi.fn() }));
vi.mock('../src/core/http', () => ({ api: request }));
vi.mock('../src/state/dialog', () => ({ confirmDialog: confirm, cancelDialogs: vi.fn() }));

type PluginState = 'active' | 'draining' | 'unloaded';
const fixture = (revision = 2, state: PluginState = 'active', busy = false) => ({
  revision,
  plugins: [{
    id: 'quark', name: '夸克网盘', version: '3.7.0', origin: 'builtin', state, busy,
    capabilities: ['inspect', 'save', 'resume', 'playback', 'remove'],
  }],
  candidates: [{
    bundle: 'fixture-drive', digest: 'fixture-digest-a', manifest: { id: 'fixture', name: '测试网盘', version: '1.2.0' },
  }],
  errors: [],
});
const writes = () => request.mock.calls.filter(([, options]) => options?.method === 'PUT');
function dialog(id: string) {
  return within(document.getElementById(id + 'Dialog')!);
}
async function openBuiltin() {
  fireEvent.click(screen.getByText('高级：网盘驱动维护'));
  fireEvent.click(await screen.findByRole('button', { name: /夸克网盘/ }));
}
async function openCandidate() {
  const maintenance = document.getElementById('drivePluginMaintenance') as HTMLDetailsElement;
  if (!maintenance.open) fireEvent.click(screen.getByText('高级：网盘驱动维护'));
  fireEvent.click(await screen.findByRole('button', { name: /测试网盘/ }));
}
beforeEach(() => {
  request.mockReset();
  confirm.mockReset();
  confirm.mockResolvedValue(true);
});

describe('网盘驱动管理', () => {
  it('发现和查看清单只读取，不加载代码或发送写请求', async () => {
    request.mockResolvedValue(fixture());
    render(<DrivePluginSection />);
    await openCandidate();
    expect(dialog('drive-plugin-candidate-0').getByText('fixture-drive')).toBeTruthy();
    fireEvent.click(document.getElementById('drive-plugin-candidate-0Close')!);
    fireEvent.click(screen.getByRole('button', { name: '重新发现驱动' }));
    await screen.findByText('驱动清单已更新。');
    expect(request.mock.calls).toHaveLength(2);
    expect(request.mock.calls.every(([path, options]) => path === '/api/admin/drive-plugins' && !options?.method)).toBe(true);
    expect(writes()).toHaveLength(0);
    expect(confirm).not.toHaveBeenCalled();
  });

  it('取消停止接单不提交，确认明确驱动范围并保留原数据', async () => {
    request.mockResolvedValue(fixture());
    confirm.mockResolvedValue(false);
    const changed = vi.fn();
    render(<DrivePluginSection onChanged={changed} />);
    await openBuiltin();
    fireEvent.click(dialog('drive-plugin-quark').getByRole('button', { name: '停止接单' }));
    await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
    expect(confirm.mock.calls[0]?.[0]).toMatchObject({
      confirmText: '停止接单并等待',
      details: [{ label: '驱动 ID', value: 'quark' }],
    });
    expect(confirm.mock.calls[0]?.[0].body).toContain('原有数据和凭据保留');
    expect(writes()).toHaveLength(0);
    expect(changed).not.toHaveBeenCalled();
    expect(document.getElementById('drive-plugin-quarkDialog')?.hasAttribute('open')).toBe(true);
  });

  it('有在途操作时禁止卸载，手动刷新空闲后才提供危险确认', async () => {
    request.mockResolvedValueOnce(fixture(2, 'draining', true)).mockResolvedValue(fixture(3, 'draining'));
    render(<DrivePluginSection />);
    await openBuiltin();
    const unload = dialog('drive-plugin-quark').getByRole('button', { name: '卸载驱动' }) as HTMLButtonElement;
    expect(unload.disabled).toBe(true);
    fireEvent.click(unload);
    expect(writes()).toHaveLength(0);
    expect(confirm).not.toHaveBeenCalled();
    fireEvent.click(dialog('drive-plugin-quark').getByRole('button', { name: '刷新状态' }));
    await screen.findByText('驱动清单已更新。');
    expect((dialog('drive-plugin-quark').getByRole('button', { name: '卸载驱动' }) as HTMLButtonElement).disabled).toBe(false);
    confirm.mockResolvedValue(false);
    fireEvent.click(dialog('drive-plugin-quark').getByRole('button', { name: '卸载驱动' }));
    await waitFor(() => expect(confirm).toHaveBeenCalledOnce());
    expect(confirm.mock.calls[0]?.[0]).toMatchObject({
      tone: 'danger', confirmText: '卸载此驱动', details: [{ label: '驱动 ID', value: 'quark' }],
    });
    expect(confirm.mock.calls[0]?.[0].body).toContain('无法通过此驱动');
    expect(writes()).toHaveLength(0);
  });

  it('CAS冲突保留所选版本，显式重读后用新revision加载并通知父页面', async () => {
    let gets = 0;
    let attempts = 0;
    request.mockImplementation(async (_path: string, options?: RequestInit) => {
      if (options?.method === 'PUT') {
        if (++attempts === 1) throw new Error('版本冲突');
        return { ...fixture(10), plugins: [
          ...fixture().plugins,
          { id: 'fixture', name: '测试网盘', version: '1.2.0', origin: 'plugin', state: 'active', busy: false, capabilities: ['inspect'] },
        ] };
      }
      return fixture(++gets === 1 ? 2 : 9);
    });
    const changed = vi.fn();
    render(<DrivePluginSection onChanged={changed} />);
    await openCandidate();
    fireEvent.click(dialog('drive-plugin-candidate-0').getByRole('button', { name: '加载此版本' }));
    await screen.findByText(/版本冲突.*当前清单与操作对象已保留/);
    expect(JSON.parse(String(writes()[0]?.[1]?.body))).toEqual({
      revision: 2, action: 'load', bundle: 'fixture-drive', digest: 'fixture-digest-a',
    });
    expect(changed).not.toHaveBeenCalled();
    fireEvent.click(document.getElementById('drive-plugin-candidate-0Close')!);
    await openCandidate();
    expect(dialog('drive-plugin-candidate-0').getByText('1.2.0')).toBeTruthy();
    expect((dialog('drive-plugin-candidate-0').getByRole('button', { name: '加载此版本' }) as HTMLButtonElement).disabled).toBe(true);
    confirm.mockResolvedValueOnce(false);
    const refresh = dialog('drive-plugin-candidate-0').getByRole('button', { name: '重新发现并核对' }) as HTMLButtonElement;
    fireEvent.click(refresh);
    await waitFor(() => {
      expect(confirm).toHaveBeenCalledOnce();
      expect(refresh.disabled).toBe(false);
    });
    expect(gets).toBe(1);
    fireEvent.click(refresh);
    await screen.findByText('驱动清单已更新。');
    fireEvent.click(dialog('drive-plugin-candidate-0').getByRole('button', { name: '加载此版本' }));
    await waitFor(() => expect(changed).toHaveBeenCalledOnce());
    expect(JSON.parse(String(writes()[1]?.[1]?.body))).toEqual({
      revision: 9, action: 'load', bundle: 'fixture-drive', digest: 'fixture-digest-a',
    });
  });

  it('内建加载不带安装包，重复点击和离页迟到响应不会重提或触发旧回调', async () => {
    let release!: (value: ReturnType<typeof fixture>) => void;
    request.mockImplementation(async (_path: string, options?: RequestInit) => {
      if (options?.method === 'PUT') return new Promise(resolve => { release = resolve; });
      return fixture(2, 'unloaded');
    });
    const changed = vi.fn();
    const page = render(<DrivePluginSection onChanged={changed} />);
    await openBuiltin();
    const load = dialog('drive-plugin-quark').getByRole('button', { name: '加载驱动' });
    fireEvent.click(load);
    fireEvent.click(load);
    await waitFor(() => expect(writes()).toHaveLength(1));
    expect(JSON.parse(String(writes()[0]?.[1]?.body))).toEqual({ revision: 2, action: 'load' });
    const signal = writes()[0]?.[1]?.signal as AbortSignal;
    page.unmount();
    expect(signal.aborted).toBe(true);
    const nextChanged = vi.fn();
    render(<DrivePluginSection onChanged={nextChanged} />);
    await openBuiltin();
    await act(async () => { release(fixture(3)); });
    expect(changed).not.toHaveBeenCalled();
    expect(nextChanged).not.toHaveBeenCalled();
    expect(dialog('drive-plugin-quark').getByText('已卸载')).toBeTruthy();
    expect(screen.queryByText('驱动已加载。请核对网盘配置后再使用。')).toBeNull();
    expect(writes()).toHaveLength(1);
  });
});
