import { signal } from '@preact/signals';
import { cancelDialogs } from './dialog';
import { dirtyRegistry } from './dirty';

export function createSession() {
  let token = '';
  let epoch = 0;
  let controller = new AbortController();
  const rotate = (next: string) => {
    controller.abort();
    controller = new AbortController();
    token = next;
    return ++epoch;
  };
  return {
    connect: (value: string) => rotate(String(value).trim()),
    disconnect: () => rotate(''),
    snapshot: () => ({ token, epoch, signal: controller.signal }),
    isCurrent: (value: number) => value === epoch,
    get token() { return token; },
    get epoch() { return epoch; },
  };
}
export const session = createSession();
export const authenticated = signal(false);
export const sessionEpoch = signal(0);
export const connecting = signal(false);
export const backgroundJob = signal<{ id: string; title: string; status?: string } | null>(null);
export const health = signal({ status: '正在检查服务', version: '', needsSetup: false });
export type Theme = 'light' | 'dark';
export const theme = signal<Theme>(
  typeof matchMedia !== 'undefined' && matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light',
);
let themeOverridden = false;
export function toggleTheme() {
  themeOverridden = true;
  theme.value = theme.value === 'dark' ? 'light' : 'dark';
}
export function watchSystemTheme() {
  const media = matchMedia('(prefers-color-scheme: dark)');
  const changed = () => {
    if (!themeOverridden) theme.value = media.matches ? 'dark' : 'light';
  };
  changed();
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
}
export function connectSession(token: string) {
  cancelDialogs(); dirtyRegistry.clear(); backgroundJob.value = null;
  session.connect(token);
  sessionEpoch.value = session.epoch;
  authenticated.value = false;
}
