import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/preact';
import { Shell } from '../src/components/Shell';
import { ConfirmDialog } from '../src/components/ConfirmDialog';
import { confirmDialog, cancelDialogs } from '../src/state/dialog';
import { ObiStrip } from '../src/components/ObiStrip';
import { CalibratedGauge } from '../src/components/CalibratedGauge';
import { ReportViewer } from '../src/components/ReportViewer';
import { ResponsiveTable } from '../src/components/ResponsiveTable';
import { notify, notices, clearNotifications } from '../src/state/feedback';
import { authenticated, backgroundJob, connectSession, disconnect, logout, session, theme } from '../src/state/session';
import { BusinessDialog } from '../src/components/BusinessDialog';
import { dirtyRegistry } from '../src/state/dirty';
import { cinemaSection, cinemaVisit, resetCinemaHistory } from '../src/state/cinemaHistory';
import { route, startRouter, stopRouter } from '../src/state/router';
import {
  adminAttentionCount,
  launcherOpenRequested,
  playbackDock,
} from '../src/state/workspace';

afterEach(() => {
  stopRouter();
  dirtyRegistry.clear();
  disconnect();
  theme.value = 'dark';
  cancelDialogs();
  clearNotifications();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

async function mountShell(hash = '#cinema') {
  window.history.replaceState(null, '', hash);
  theme.value = 'dark';
  resetCinemaHistory();
  launcherOpenRequested.value = 0;
  adminAttentionCount.value = 0;
  await act(async () => {
    await startRouter();
    authenticated.value = true;
  });
  return render(<><Shell /><ConfirmDialog /></>);
}

describe('方案 A shell navigation', () => {
  it.each([
    ['confirmed', async () => Response.json({ ok: true }), '已退出管理。', 'info'],
    ['storage', async () => Response.json({ code: 'session_store_unavailable' }, { status: 503 }), '未能保存退出记录', 'error'],
    ['offline', async () => { throw new Error('offline'); }, '无法确认服务器已退出', 'error'],
    ['invalid response', async () => new Response('<html>'), '无法确认服务器已退出', 'error'],
  ] as const)('reports the actual logout result for %s', async (_, handler, message, tone) => {
    const request = vi.fn(handler);
    vi.stubGlobal('fetch', request);
    const { container } = await mountShell('#admin');
    fireEvent.click(container.querySelector('#disconnect')!);
    await waitFor(() => expect(notices.value[0]?.message).toContain(message));
    expect(notices.value[0]?.tone).toBe(tone);
    expect(request).toHaveBeenCalledTimes(1);
    expect(authenticated.value).toBe(false);
    expect(container.querySelector('#connection')).not.toBeNull();
  });

  it('aborts page work immediately and ignores duplicate or late logout results', async () => {
    let finish!: (response: Response) => void;
    const request = vi.fn(() => new Promise<Response>((resolve) => { finish = resolve; }));
    vi.stubGlobal('fetch', request);
    connectSession('synthetic-old');
    authenticated.value = true;
    const before = session.snapshot();
    const pending = logout();
    expect(before.signal.aborted).toBe(true);
    await expect(logout()).resolves.toBeUndefined();
    expect(request).toHaveBeenCalledTimes(1);
    connectSession('synthetic-new');
    finish(Response.json({ ok: true }));
    await expect(pending).resolves.toBeUndefined();
    expect(session.active).toBe(true);
  });

  it('starts in the dark theme and toggles light and dark from the top bar', async () => {
    const { container } = await mountShell();
    const toggle = container.querySelector<HTMLButtonElement>('#themeToggle')!;

    expect(document.documentElement.dataset.theme).toBe('dark');
    expect(toggle.getAttribute('aria-label')).toBe('切换浅色主题');
    fireEvent.click(toggle);
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe('light'));
    expect(toggle.getAttribute('aria-label')).toBe('切换深色主题');
    fireEvent.click(toggle);
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe('dark'));
  });

  it('switches cinema sections, opens management, and guards a dirty return to cinema', async () => {
    const { container } = await mountShell();
    const workspace = container.querySelector<HTMLElement>('#workspace')!;
    const cinemaButtons = Array.from(container.querySelectorAll<HTMLButtonElement>('.cinema-nav button'));

    expect(location.hash).toBe('#cinema');
    expect(workspace.classList.contains('is-cinema-mode')).toBe(true);
    for (const [label, section] of [
      ['今日', 'today'],
      ['片库', 'library'],
      ['发现', 'discover'],
      ['追更', 'following'],
    ] as const) {
      const button = cinemaButtons.find((item) => item.textContent === label)!;
      fireEvent.click(button);
      await waitFor(() => expect(cinemaSection.value).toBe(section));
      expect(button.getAttribute('aria-current')).toBe('page');
    }

    fireEvent.click(container.querySelector('.search-tool')!);
    await waitFor(() => expect(cinemaVisit.value).toMatchObject({ section: 'following', search: true }));
    fireEvent.click(container.querySelector('.admin-tool')!);
    await waitFor(() => expect(route.value.tab).toBe('admin'));
    expect(workspace.classList.contains('is-admin-mode')).toBe(true);
    expect(screen.getByRole('button', { name: '回到点播' })).toBeTruthy();

    dirtyRegistry.set('admin', true);
    fireEvent.click(screen.getByRole('button', { name: '回到点播' }));
    await waitFor(() => expect(screen.getByText('尚有未保存的修改')).toBeTruthy());
    expect(location.hash).toBe('#admin');
    expect(workspace.classList.contains('is-admin-mode')).toBe(true);
    fireEvent.click(container.querySelector<HTMLButtonElement>('#confirmDialogCancel')!);
    await waitFor(() => expect(container.querySelector('#confirmDialog')?.hasAttribute('open')).toBe(false));
    expect(route.value.tab).toBe('admin');
  });
});

describe('shared native components', () => {
  it('renders independent Obi state slots and a bounded calibrated gauge without inline styles', () => {
    const { container } = render(<><ObiStrip items={[{ label: '代码支持', value: '支持' }, { label: '依赖配置', value: '待配置' }]} />
      <CalibratedGauge value={120} marks={[{ value: 70, label: '70% 回落' }, { value: 85, label: '85% 触发' }]} /></>);
    expect(screen.getByText('代码支持')).toBeTruthy();
    expect(screen.getByRole('meter').getAttribute('aria-valuenow')).toBe('100');
    expect(container.querySelector('[style]')).toBeNull();
  });
  it('keeps stable tbody IDs and field labels in responsive records', () => {
    const { container } = render(<ResponsiveTable id="stagingRows" rows={[{ id: 'a', title: '合成作品' }]}
      rowKey={(row) => row.id} columns={[{ key: 'title', label: '作品', render: (row) => <><strong>{row.title}</strong><small>第 2 季 · 第 3 集</small></> }]} />);
    expect(container.querySelector('#stagingRows td')?.getAttribute('data-label')).toBe('作品');
    const value = container.querySelector('#stagingRows td > .cell-value');
    expect(value?.querySelector('strong')?.textContent).toBe('合成作品');
    expect(value?.querySelector('small')?.textContent).toBe('第 2 季 · 第 3 集');
  });
  it('shows NFO before/after fields and subtitle line-level changes', () => {
    render(<ReportViewer value={{ changes: [
      { file: 'movie.nfo', diff: [{ field: 'title', before: '旧片名', after: '新片名' }] },
      { file: 'episode.srt', diff: [{ line: 4, before: '广告对白', action: 'blank_ad_dialogue' }] },
    ] }} />);
    expect(screen.getByText('旧片名')).toBeTruthy(); expect(screen.getByText('新片名')).toBeTruthy();
    expect(screen.getByText('广告对白').tagName).toBe('DEL');
    expect(screen.getByText('清空广告对白，保留时间轴')).toBeTruthy();
  });
  it('resolves cancel and confirmation using an actual dialog', async () => {
    render(<ConfirmDialog />);
    const pending = confirmDialog({ title: '核查并重置', body: '仅在保护核验通过后执行。', tone: 'danger' });
    await waitFor(() => expect(screen.getByRole('dialog')).toBeTruthy());
    fireEvent.click(screen.getByText('取消')); await expect(pending).resolves.toBe(false);
    const accepted = confirmDialog({ title: '保存设置', body: '确认保存当前设置。' });
    await waitFor(() => expect(screen.getByText('保存设置')).toBeTruthy());
    fireEvent.click(document.getElementById('confirmDialogAccept')!); await expect(accepted).resolves.toBe(true);
  });
});


describe('dialog and feedback lifecycle', () => {
  it('closes on an intentional backdrop press but ignores a drag from dialog content', () => {
    const onClose = vi.fn();
    const { container } = render(<BusinessDialog id="business" titleId="businessTitle"
      title="合成详情" closeId="businessClose" onClose={onClose}><p id="businessText">可选择的详情文字</p></BusinessDialog>);
    const dialog = container.querySelector<HTMLDialogElement>('#business')!;
    const content = container.querySelector('#businessText')!;
    content.dispatchEvent(new Event('pointerdown', { bubbles: true }));
    fireEvent.click(dialog);
    expect(onClose).not.toHaveBeenCalled();
    dialog.dispatchEvent(new Event('pointerdown', { bubbles: true }));
    fireEvent.click(dialog);
    expect(onClose).toHaveBeenCalledOnce();
  });
  it('deduplicates repeated notices, expires them, and clears every pending timer', () => {
    vi.useFakeTimers();
    notify('设置已保存', 'success'); notify('设置已保存', 'success');
    expect(notices.value).toHaveLength(1);
    vi.advanceTimersByTime(6500); expect(notices.value).toHaveLength(0);
    notify('不可见的旧提示'); clearNotifications();
    expect(notices.value).toHaveLength(0); expect(vi.getTimerCount()).toBe(0);
  });
  it('queues dialogs and cancels the active and queued promises on disconnect or reconnect', async () => {
    render(<ConfirmDialog />);
    const first = confirmDialog({ title: '第一项', body: '等待确认。' });
    const second = confirmDialog({ title: '第二项', body: '按顺序确认。' });
    await waitFor(() => expect(screen.getByText('第一项')).toBeTruthy());
    fireEvent.click(document.getElementById('confirmDialogAccept')!);
    await expect(first).resolves.toBe(true);
    await waitFor(() => expect(screen.getByText('第二项')).toBeTruthy());
    const third = confirmDialog({ title: '第三项', body: '尚未展示。' });
    disconnect();
    await expect(second).resolves.toBe(false); await expect(third).resolves.toBe(false);
    const reconnecting = confirmDialog({ title: '重连前确认', body: '不能跨会话保留。' });
    connectSession('synthetic-only'); await expect(reconnecting).resolves.toBe(false); disconnect();
  });
  it('cancels Escape and restores the original control focus', async () => {
    const { container } = render(<><button id="origin">打开确认</button><ConfirmDialog /></>);
    const origin = container.querySelector<HTMLButtonElement>('#origin')!; origin.focus();
    const pending = confirmDialog({ title: '保护核验', body: '可以返回核对。' });
    await waitFor(() => expect(document.activeElement?.id).toBe('confirmDialogCancel'));
    fireEvent(document.getElementById('confirmDialog')!, new Event('cancel', { cancelable: true }));
    await expect(pending).resolves.toBe(false);
    await waitFor(() => expect(document.activeElement).toBe(origin));
  });
});

describe('Plan A launcher and mobile bottom navigation', () => {
  it('opens desktop launcher popover via ⊞ and switches routes via bottom bar without inline styles', async () => {
    const { container } = await mountShell('#cinema');
    fireEvent.click(container.querySelector('#mobileNavToggle')!);
    await waitFor(() => expect(container.querySelector('#launcherPanel')).toBeTruthy());
    expect(container.querySelector('#launcherPanel')?.textContent).toContain('全部功能');

    const bottomBtns = Array.from(container.querySelectorAll<HTMLButtonElement>('.mobile-bottom button'));
    expect(bottomBtns.map((b) => b.textContent)).toEqual(['首页', '片库', '追更', '管理']);
    fireEvent.click(bottomBtns[3]);
    await waitFor(() => expect(route.value.tab).toBe('admin'));
    expect(container.querySelector('#launcherPanel')).toBeNull();
    expect(container.querySelector('[style]')).toBeNull();
  });

  it('opens the task from the management header and restores focus after Escape', async () => {
    const item = { id: 42, media_type: 'tv' as const, title: '合成作品' };
    backgroundJob.value = {
      catalogue: { item, season: 2, episodes: [], seasons: [] },
      work: { id: 42, media_type: 'tv', season: 2, episode: 3, variant: 'hdr' },
      job: { id: 'job-a', title: item.title, message: '已就绪', data: { state: 'ready', message: '已就绪' } },
    };
    const { container } = await mountShell('#configuration');
    const trigger = screen.getByRole('button', { name: /点播任务，合成作品，离开时播放就绪/ });
    expect(trigger.closest('.topbar')).toBeTruthy();
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(trigger);
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    const primary = screen.getByRole('button', { name: '返回任务' });
    primary.focus();
    fireEvent.keyDown(primary, { key: 'Escape' });
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(document.activeElement).toBe(trigger);

    fireEvent.click(trigger);
    fireEvent.click(primary);
    await waitFor(() => expect(route.value.tab).toBe('cinema'));
    expect(cinemaVisit.value.item).toMatchObject({ id: 42, media_type: 'tv', season: 2, episode: 3, variant: 'hdr' });
    expect(container.querySelector('.task-shortcut')).toBeNull();
    expect(JSON.stringify(history.state)).not.toMatch(/合成作品|job-a/);
    disconnect();
    expect(backgroundJob.value).toBeNull();
  });

  it('keeps the active player actions on the cinema page only', async () => {
    const onPrimary = vi.fn();
    const onDismiss = vi.fn();
    playbackDock.value = {
      title: '合成作品', subtitle: '第 1 季 · 第 1 集', status: '已就绪',
      playUrl: '/play?fixture=1', onPrimary, onDismiss,
    };
    const { container } = await mountShell();
    fireEvent.click(screen.getByRole('button', { name: '试播 / 查看' }));
    expect(onPrimary).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole('button', { name: '收起播放条' }));
    expect(onDismiss).toHaveBeenCalledOnce();
    fireEvent.click(container.querySelector('.admin-tool')!);
    await waitFor(() => expect(route.value.tab).toBe('admin'));
    expect(screen.queryByRole('button', { name: '试播 / 查看' })).toBeNull();
  });
});

