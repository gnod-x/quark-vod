import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/preact';
import { ConfirmDialog } from '../src/components/ConfirmDialog';
import { friendly } from '../src/core/errors';
import LifecyclePage from '../src/pages/storage/LifecyclePage';
import { cancelDialogs } from '../src/state/dialog';
import { clearNotifications } from '../src/state/feedback';

const request = vi.hoisted(() => vi.fn());
vi.mock('../src/core/http', () => ({ api: request }));

const work = { cat: '剧集', title: '同名作品' };
const pin = { ...work, reason: 'manual', pinned_at: 1_760_000_000 };
const path = '/api/admin/lifecycle';

function showPage(pins: object[]) {
  request.mockResolvedValue({ queue: [], pins, bans: [] });
  render(<><LifecyclePage /><ConfirmDialog /></>);
}

function posted() {
  return request.mock.calls
    .filter(([, options]) => options.method === 'POST')
    .map(([url, options]) => ({ url, body: JSON.parse(options.body) }));
}

describe('作品保护', () => {
  beforeEach(() => { request.mockReset(); });
  afterEach(() => {
    cancelDialogs();
    clearNotifications();
  });

  it('keeps same-title rows distinct across a refresh and submits only the confirmed pin', async () => {
    const first = { ...pin, id: 18 };
    const second = { ...pin, id: 32 };
    showPage([first, second]);
    const selected = (await screen.findAllByRole('button', { name: '取消标记' }))[1];

    request.mockResolvedValueOnce({ queue: [], pins: [second, first], bans: [] });
    fireEvent.click(screen.getByRole('button', { name: '刷新保护状态' }));
    await waitFor(() => expect(screen.getAllByRole('button', { name: '取消标记' })[0]).toBe(selected));

    fireEvent.click(selected);
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('#32')).toBeTruthy();
    expect(posted()).toEqual([]);
    request.mockResolvedValueOnce({ ok: true }).mockResolvedValueOnce({ queue: [], pins: [first], bans: [] });
    fireEvent.click(within(dialog).getByRole('button', { name: '取消此作品保护' }));

    await waitFor(() => expect(screen.getAllByRole('button', { name: '取消标记' })).toHaveLength(1));
    expect(posted()).toEqual([{ url: path, body: { action: 'unpin', ...work, id: 32 } }]);
    expect(screen.getByText(/标记 #18/)).toBeTruthy();
    expect(screen.queryByText(/标记 #32/)).toBeNull();
  });

  it.each([undefined, 0, -1, '23'])('uses the legacy title scope without a positive numeric id (%s)', async id => {
    showPage([{ ...pin, id }]);
    fireEvent.click(await screen.findByRole('button', { name: '取消标记' }));
    fireEvent.click(await screen.findByRole('button', { name: '取消此作品保护' }));
    await screen.findByText('作品保护标记已取消。');
    expect(posted()).toEqual([{ url: path, body: { action: 'unpin', ...work } }]);
  });

  it('does not submit a cancelled confirmation', async () => {
    showPage([{ ...pin, id: 11 }]);
    fireEvent.click(await screen.findByRole('button', { name: '取消标记' }));
    fireEvent.click(await screen.findByRole('button', { name: '取消' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(posted()).toEqual([]);
  });

  it('keeps a subscription-protected pin visible after a conflict and never retries by title', async () => {
    showPage([{ ...pin, id: 42, reason: 'subscribed' }]);
    fireEvent.click(await screen.findByRole('button', { name: '取消标记' }));
    const message = friendly({ code: 'pin_protected_by_subscription' }, 409);
    request.mockRejectedValueOnce(new Error(message));
    fireEvent.click(await screen.findByRole('button', { name: '取消此作品保护' }));
    await screen.findByText(/取消对应季的追更订阅/);
    expect(screen.getByText(/标记 #42/)).toBeTruthy();
    expect(posted()).toEqual([{ url: path, body: { action: 'unpin', ...work, id: 42 } }]);
  });
});
