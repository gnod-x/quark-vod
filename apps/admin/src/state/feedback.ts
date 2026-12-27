import { signal } from '@preact/signals';
import { redactText } from '../core/format';

export type Tone = 'info' | 'success' | 'warning' | 'error';
export interface Notice { id: number; message: string; tone: Tone }
export const notices = signal<Notice[]>([]);
let sequence = 0;
const timers = new Map<number, ReturnType<typeof setTimeout>>();
export function dismissNotice(id: number) {
  clearTimeout(timers.get(id));
  timers.delete(id);
  notices.value = notices.value.filter((item) => item.id !== id);
}
export function notify(message: string, tone: Tone = 'info') {
  const safeMessage = redactText(message);
  const existing = notices.value.find((item) => item.message === safeMessage && item.tone === tone);
  if (existing) {
    clearTimeout(timers.get(existing.id));
    timers.set(existing.id, setTimeout(() => dismissNotice(existing.id), tone === 'error' ? 12000 : 6500));
    return;
  }
  const id = ++sequence;
  const oldest = notices.value.length >= 4 ? notices.value[0]?.id : undefined;
  if (oldest !== undefined) dismissNotice(oldest);
  notices.value = [...notices.value, { id, message: safeMessage, tone }];
  timers.set(id, setTimeout(() => dismissNotice(id), tone === 'error' ? 12000 : 6500));
}
export function clearNotifications() {
  for (const timer of timers.values()) clearTimeout(timer);
  timers.clear();
  notices.value = [];
}
