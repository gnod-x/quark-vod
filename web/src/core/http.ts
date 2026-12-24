import { BASE } from './base';
import { friendly, errorCode } from './errors';
import { combineSignals, staleSession } from './sequence';
import { session, disconnect, revokeBrowserSession } from '../state/session';
import { notify } from '../state/feedback';
import { cancelDialogs } from '../state/dialog';

export class ApiError extends Error {
  constructor(message: string, public status: number, public code: string) { super(message); }
}
export function createHttpClient({
  base = '', sessionState = session,
  onUnauthorized = (_epoch: number) => {}, fetchImpl = globalThis.fetch,
}: {
  base?: string;
  sessionState?: ReturnType<typeof import('../state/session').createSession>;
  onUnauthorized?: (epoch: number) => void;
  fetchImpl?: typeof fetch;
} = {}) {
  return async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
    const snapshot = sessionState.snapshot();
    if (!snapshot.token && !snapshot.cookieSession) throw staleSession();
    const headers = new Headers(options.headers);
    if (snapshot.token) headers.set('Authorization', 'Bearer ' + snapshot.token);
    if (options.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
    const controller = combineSignals([snapshot.signal, options.signal]);
    const assertCurrent = () => {
      if (!sessionState.isCurrent(snapshot.epoch) || controller.signal.aborted) throw staleSession();
    };
    try {
      let response: Response;
      try {
        response = await fetchImpl(base + path, {
          ...options, headers, signal: controller.signal, cache: 'no-store', credentials: 'same-origin',
        });
      } catch (error) {
        assertCurrent();
        if (error instanceof Error && error.name === 'AbortError') throw staleSession();
        throw new Error('无法连接点播服务，请检查网络后重试。');
      }
      assertCurrent();
      let data: unknown;
      try { data = await response.json(); }
      catch { assertCurrent(); throw new Error('服务返回了无法识别的响应，请确认代理路径。'); }
      assertCurrent();
      if (!response.ok) {
        if (response.status === 401) onUnauthorized(snapshot.epoch);
        throw new ApiError(friendly(data, response.status, {
          retryAfter: response.headers.get('Retry-After'),
        }), response.status, errorCode(data));
      }
      return data as T;
    } finally {
      controller.abort();
    }
  };
}
export const api = createHttpClient({
  base: BASE,
  onUnauthorized(epoch) {
    if (!session.isCurrent(epoch)) return;
    void revokeBrowserSession();
    disconnect(); cancelDialogs();
    notify('管理会话已失效，请重新连接。', 'error');
  },
});
