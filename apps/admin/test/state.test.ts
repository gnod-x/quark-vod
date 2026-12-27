import { describe, expect, it, vi } from 'vitest';
import { createSession } from '../src/state/session';
import { createDirtyRegistry } from '../src/state/dirty';
import { createRouter } from '../src/state/router';
import type { Route, RouterHost } from '../src/state/router';
import { createHttpClient } from '../src/core/http';
import { createPageScope } from '../src/core/hooks';
import { createSequence } from '../src/core/sequence';

function browserHost() {
  const listeners = new Map<string, () => void>();
  const stack: Array<{ hash: string; state: unknown }> = [{ hash: '#cinema', state: null }];
  let index = 0;
  const host: RouterHost = {
    location: { hash: '#cinema' },
    addEventListener: (name, callback) => { listeners.set(name, callback); },
    removeEventListener: (name) => { listeners.delete(name); },
    history: {
      get state() { return stack[index].state; },
      pushState(state: unknown, _title: string, url?: string | URL | null) {
        stack.splice(++index); stack.push({ hash: String(url), state }); host.location.hash = String(url);
      },
      replaceState(state: unknown, _title: string, url?: string | URL | null) {
        stack[index] = { hash: String(url), state }; host.location.hash = String(url);
      },
      go(delta = 0) {
        index = Math.min(stack.length - 1, Math.max(0, index + delta)); host.location.hash = stack[index].hash;
        queueMicrotask(() => { listeners.get('popstate')?.(); listeners.get('hashchange')?.(); });
      },
    },
  };
  return { host, listeners, step: async (delta: number) => { host.history.go(delta); await new Promise((resolve) => setTimeout(resolve, 0)); } };
}
describe('session and request races', () => {
  it('rotates epochs and aborts the old session immediately', () => {
    const session = createSession(); session.connect('synthetic-old'); const old = session.snapshot();
    session.connect('synthetic-new');
    expect(old.signal.aborted).toBe(true); expect(session.isCurrent(old.epoch)).toBe(false);
    session.disconnect(); expect(session.token).toBe('');
  });
  it('rejects late old-session 401 without disconnecting its replacement', async () => {
    const session = createSession(); session.connect('synthetic-old');
    let finish: (response: Response) => void = () => {};
    const unauthorized = vi.fn();
    const client = createHttpClient({ sessionState: session, onUnauthorized: unauthorized,
      fetchImpl: () => new Promise((resolve) => { finish = resolve; }), });
    const pending = client('/api/admin/overview'); session.connect('synthetic-new');
    finish(Response.json({ code: 'unauthorized' }, { status: 401 }));
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
    expect(unauthorized).not.toHaveBeenCalled(); expect(session.token).toBe('synthetic-new');
  });
  it('preserves proxy prefixes and releases abort listeners after polling requests', async () => {
    const session = createSession(); session.connect('synthetic-only');
    const fetcher = vi.fn<typeof fetch>(async (_url, options) => {
      expect(new Headers(options?.headers).get('Authorization')).toBe('Bearer synthetic-only');
      return Response.json({ ok: true });
    });
    const client = createHttpClient({ base: '/services/vod', sessionState: session, fetchImpl: fetcher });
    await client('/api/admin/overview');
    expect(fetcher.mock.calls[0][0]).toBe('/services/vod/api/admin/overview');
    expect(fetcher.mock.calls[0][1]?.signal?.aborted).toBe(true);
  });
  it('uses the HttpOnly browser session without sending the administrator token again', async () => {
    const session = createSession();
    session.connectCookie();
    const fetcher = vi.fn<typeof fetch>(async (_url, options) => {
      expect(new Headers(options?.headers).get('Authorization')).toBeNull();
      expect(options?.credentials).toBe('same-origin');
      return Response.json({ ok: true });
    });
    const client = createHttpClient({ sessionState: session, fetchImpl: fetcher });
    await client('/api/admin/overview');
    expect(session.active).toBe(true);
    expect(session.token).toBe('');
  });
  it('invalidates request sequences and rejects unloaded page responses', async () => {
    const sequence = createSequence(); const old = sequence.next(); sequence.next();
    expect(old.signal.aborted).toBe(true); expect(old.current()).toBe(false);
    let finish: (value: unknown) => void = () => {};
    const client = (<T>() => new Promise<T>((resolve) => { finish = (value) => resolve(value as T); }));
    const scope = createPageScope(client); const pending = scope.request('/api/admin/overview');
    scope.leave(); finish({ ok: true });
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
  });
});
describe('native history route contract', () => {
  it('routes same-page details and Back/Forward as full tab+run tuples', async () => {
    const browser = browserHost(); const changes: Route[] = [];
    const router = createRouter({ host: browser.host, onRoute: (next) => { changes.push(next); } });
    await router.start(); await router.navigate('#automation'); await router.navigate('#tasks/first');
    await router.navigate('#tasks/second'); await browser.step(-1); await browser.step(-1);
    expect(changes.map((item) => item.runId)).toEqual([undefined, undefined, 'first', 'second', 'first', undefined]);
    router.destroy(); expect(browser.listeners.size).toBe(0);
  });
  it('restores a cancelled Back cursor without replacing earlier history entries', async () => {
    const browser = browserHost(); const dirty = createDirtyRegistry(); let accepted = false;
    const confirmLeave = vi.fn(async () => accepted);
    const router = createRouter({ host: browser.host, dirtyRegistry: dirty, confirmLeave });
    await router.start(); await router.navigate('#configuration'); dirty.set('configuration', true);
    await browser.step(-1); expect(browser.host.location.hash).toBe('#configuration');
    await browser.step(-1); expect(browser.host.location.hash).toBe('#configuration');
    expect(confirmLeave).toHaveBeenCalledTimes(2); accepted = true;
    await browser.step(-1); expect(browser.host.location.hash).toBe('#cinema');
    await browser.step(1); expect(browser.host.location.hash).toBe('#configuration'); router.destroy();
  });
});


describe('page-owned dirty sections', () => {
  it('aggregates independent drafts and pending reviews without one section clearing another', () => {
    const dirty = createDirtyRegistry();
    dirty.set('configuration', false);
    dirty.set('drive-settings', true, 'configuration');
    dirty.set('drive-plugins', true, 'configuration');
    expect(dirty.isDirty('configuration')).toBe(true);
    expect(dirty.ids()).toEqual(['drive-settings', 'drive-plugins']);
    expect(dirty.pages()).toEqual(['configuration']);
    dirty.set('drive-settings', false, 'configuration');
    expect(dirty.isDirty('configuration')).toBe(true);
    dirty.clear('drive-plugins');
    expect(dirty.isDirty('configuration')).toBe(false);
    expect(dirty.pages()).toEqual([]);
  });
  it('keeps replacement registrations when an earlier owner unmounts', () => {
    const dirty = createDirtyRegistry();
    const removeOld = dirty.register('draft', () => true, 'configuration');
    dirty.register('draft', () => true, 'sources');
    removeOld();
    expect(dirty.isDirty('sources')).toBe(true);
    expect(dirty.isDirty('configuration')).toBe(false);
  });
  it('guards ordinary navigation and Back for child drafts, then permits an explicit discard', async () => {
    const browser = browserHost(); const dirty = createDirtyRegistry(); let accepted = false;
    const confirmLeave = vi.fn(async () => accepted);
    const router = createRouter({ host: browser.host, dirtyRegistry: dirty, confirmLeave });
    await router.start(); await router.navigate('#configuration');
    dirty.set('drive-settings', true, 'configuration');
    expect(await router.navigate('#cinema')).toBe(false);
    expect(browser.host.location.hash).toBe('#configuration');
    await browser.step(-1);
    expect(browser.host.location.hash).toBe('#configuration');
    dirty.clear('drive-settings'); dirty.set('drive-plugins', true, 'configuration');
    expect(await router.navigate('#sources')).toBe(false);
    expect(confirmLeave).toHaveBeenCalledTimes(3);
    accepted = true;
    expect(await router.navigate('#sources')).toBe(true);
    expect(browser.host.location.hash).toBe('#sources');
    router.destroy();
  });
});
