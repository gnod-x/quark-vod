import { signal } from '@preact/signals';
import { BASE } from '../core/base';
import { cancelDialogs } from './dialog';
import { dirtyRegistry } from './dirty';
import { adminAttentionCount, playbackDock } from './workspace';
import { cinemaSection, resetCinemaHistory } from './cinemaHistory';
import type { RetainedTask } from '../pages/cinema/types';

export function createSession() {
  let token = '';
  let cookieSession = false;
  let epoch = 0;
  let controller = new AbortController();
  const rotate = (next: string, persistent = false) => {
    controller.abort();
    controller = new AbortController();
    token = next;
    cookieSession = persistent;
    return ++epoch;
  };
  return {
    connect: (value: string) => rotate(String(value).trim()),
    connectCookie: () => rotate('', true),
    disconnect: () => rotate(''),
    snapshot: () => ({ token, cookieSession, epoch, signal: controller.signal }),
    isCurrent: (value: number) => value === epoch,
    get token() { return token; },
    get cookieSession() { return cookieSession; },
    get active() { return Boolean(token || cookieSession); },
    get epoch() { return epoch; },
  };
}
export const session = createSession();
export const authenticated = signal(false);
export const sessionEpoch = signal(0);
export const connecting = signal(false);
export const loggingOut = signal(false);
export const backgroundJob = signal<RetainedTask | null>(null);
export const health = signal({ status: '正在检查服务', version: '', needsSetup: false });
export type Theme = 'light' | 'dark';
export const theme = signal<Theme>('dark');
let themeOverridden = true;
export function toggleTheme() {
  themeOverridden = true;
  theme.value = theme.value === 'dark' ? 'light' : 'dark';
}
export function watchSystemTheme() {
  const media = matchMedia('(prefers-color-scheme: dark)');
  const changed = () => {
    if (!themeOverridden) theme.value = media.matches ? 'dark' : 'light';
  };
  media.addEventListener('change', changed);
  return () => media.removeEventListener('change', changed);
}
export function disconnect() {
  cancelDialogs(); dirtyRegistry.clear();
  session.disconnect();
  sessionEpoch.value = session.epoch;
  authenticated.value = false;
  connecting.value = false;
  backgroundJob.value = null;
  resetCinemaHistory();
  playbackDock.value = null;
  adminAttentionCount.value = 0;
}
export function connectSession(token: string) {
  cancelDialogs(); dirtyRegistry.clear(); backgroundJob.value = null; playbackDock.value = null;
  resetCinemaHistory(cinemaSection.peek());
  session.connect(token);
  sessionEpoch.value = session.epoch;
  authenticated.value = false;
}

export function connectCookieSession() {
  cancelDialogs(); dirtyRegistry.clear(); backgroundJob.value = null; playbackDock.value = null;
  resetCinemaHistory(cinemaSection.peek());
  session.connectCookie();
  sessionEpoch.value = session.epoch;
  authenticated.value = false;
}

export async function logout(): Promise<'confirmed' | 'storage' | 'unknown' | undefined> {
  if (loggingOut.value || !authenticated.value) return;
  loggingOut.value = true;
  disconnect();
  const epoch = session.epoch;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 10000);
  try {
    const response = await fetch(BASE + '/api/session/logout', {
      method: 'POST', cache: 'no-store', credentials: 'same-origin', signal: controller.signal,
    });
    const result = await response.json() as { ok?: boolean; code?: string };
    if (!session.isCurrent(epoch)) return;
    if (response.ok && result?.ok === true) return 'confirmed';
    if (response.status === 503 && result?.code === 'session_store_unavailable') return 'storage';
    return 'unknown';
  } catch {
    if (session.isCurrent(epoch)) return 'unknown';
  } finally {
    clearTimeout(timer);
    loggingOut.value = false;
  }
}
