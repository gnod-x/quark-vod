import { routeTab, runIdFromHash } from '../core/model';
import { signal } from '@preact/signals';
import { dirtyRegistry as defaultDirty } from './dirty';
import { confirmDialog } from './dialog';
import { clearNotifications } from './feedback';
import { cinemaSection } from './workspace';

const historyKey = '__quarkVodRoute';
export function parseRoute(hash: string = '') {
  const tab = routeTab(hash);
  return {
    tab,
    runId: tab === 'automation' ? runIdFromHash(hash) || undefined : undefined,
    hash: hash || '#cinema',
  };
}

export interface Route { tab: string; runId?: string; hash?: string; index?: number }
export interface RouterHost {
  location: { hash: string };
  history: Pick<History, 'state' | 'pushState' | 'replaceState' | 'go'>;
  addEventListener: (type: string, listener: () => void) => void;
  removeEventListener: (type: string, listener: () => void) => void;
}
export function createRouter({
  host = window, dirtyRegistry, confirmLeave = async () => true, onRoute = () => {},
}: {
  host?: RouterHost;
  dirtyRegistry?: { isDirty: (id?: string) => boolean };
  confirmLeave?: () => Promise<boolean>;
  onRoute?: (next: Route, previous: Route | null) => void | Promise<void>;
} = {}) {
  let active: Route | null = null;
  let sequence = 0;
  let started = false;
  let pendingExternal = '';
  const canonical = (route: Route) =>
    route.runId ? '#tasks/' + route.runId : '#' + route.tab;
  function historyState(route: Route, index: number) {
    const existing = host.history.state;
    return {
      ...(existing && typeof existing === 'object' ? existing : {}),
      [historyKey]: { index, hash: canonical(route) },
    };
  }
  function destinationIndex(route: Route): number {
    const stored = host.history.state?.[historyKey];
    if (
      stored &&
      Number.isInteger(stored.index) &&
      stored.hash === canonical(route)
    )
      return stored.index;
    // A user-created hash entry inherits the prior history.state in browsers.
    return active ? (active.index ?? 0) + 1 : 0;
  }
  async function apply(
    hash: string,
    { replace = false, external = false, force = false }: { replace?: boolean; external?: boolean; force?: boolean } = {},
  ) {
    const pending = ++sequence;
    const next: Route = parseRoute(hash);
    const previous = active;
    next.index = external
      ? destinationIndex(next)
      : previous
        ? (previous.index ?? 0) + (replace ? 0 : 1)
        : 0;
    if (external)
      host.history.replaceState(historyState(next, next.index ?? 0), '', hash);
    if (
      !force &&
      previous &&
      next.tab !== previous.tab &&
      dirtyRegistry?.isDirty(previous.tab)
    ) {
      const accepted = await confirmLeave();
      if (pending !== sequence) return false;
      if (!accepted) {
        if (external) {
          const delta = (previous.index ?? 0) - (next.index ?? 0);
          if (delta && typeof host.history.go === 'function')
            host.history.go(delta);
          else
            host.history.replaceState(
              historyState(previous, previous.index ?? 0),
              '',
              canonical(previous),
            );
        }
        return false;
      }
    }
    if (pending !== sequence) return false;
    active = next;
    const target = canonical(next);
    if (!external) {
      host.history[replace ? 'replaceState' : 'pushState'](
        historyState(next, next.index ?? 0),
        '',
        target,
      );
    } else if (target !== host.location.hash) {
      host.history.replaceState(historyState(next, next.index ?? 0), '', target);
    }
    await onRoute(next, previous);
    return true;
  }
  const changed = () => {
    const hash = host.location.hash;
    const index = host.history.state?.[historyKey]?.index;
    const key = String(index) + ':' + hash;
    if (
      (active && canonical(active) === hash && active.index === index) ||
      pendingExternal === key
    )
      return;
    pendingExternal = key;
    void apply(hash, { external: true }).finally(() => {
      if (pendingExternal === key) pendingExternal = '';
    });
  };
  return {
    start() {
      if (!started) {
        host.addEventListener('hashchange', changed);
        host.addEventListener('popstate', changed);
        started = true;
      }
      return apply(host.location.hash, { replace: true, force: true });
    },
    navigate(hash: string, options: { replace?: boolean; force?: boolean } = {}) {
      return apply(hash.startsWith('#') ? hash : '#' + hash, options);
    },
    refresh() {
      return apply(host.location.hash, { replace: true, force: true });
    },
    get route() {
      return active;
    },
    destroy() {
      sequence++;
      host.removeEventListener('hashchange', changed);
      host.removeEventListener('popstate', changed);
      started = false;
    },
  };
}

export const route = signal<{ tab: string; runId?: string }>(parseRoute(
  typeof location === 'undefined' ? '' : location.hash,
));
const router = createRouter({
  dirtyRegistry: defaultDirty,
  confirmLeave: () => confirmDialog({
    title: '尚有未保存的修改', body: '本页还有未保存的输入或待核对的操作结果。离开将丢失这些本地状态。是否继续？',
    confirmText: '放弃更改并离开', cancelText: '继续编辑', tone: 'danger',
  }),
  onRoute(next) {
    clearNotifications();
    const raw = (next.hash || '').replace(/^#/, '').split('/')[0];
    if (raw === 'today' || raw === 'library' || raw === 'discover' || raw === 'following') {
      cinemaSection.value = raw;
    }
    route.value = { tab: next.tab, runId: next.runId };
  },
});
export const navigate = (hash: string): Promise<boolean> => router.navigate(hash);
export const startRouter = () => router.start();
export const stopRouter = () => router.destroy();
