import { routeTab, runIdFromHash } from '../core/model';
import { signal } from '@preact/signals';
import { dirtyRegistry as defaultDirty } from './dirty';
import { confirmDialog } from './dialog';
import { clearNotifications } from './feedback';
import { enterCinema, leaveCinema, type CinemaDestination } from './cinemaHistory';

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
interface NavigationOptions { replace?: boolean; force?: boolean; cinema?: CinemaDestination }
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
  onRoute?: (next: Route, previous: Route | null, options: { restore: boolean; cinema?: CinemaDestination }) => void | Promise<void>;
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
  function storedIndex(route: Route): number | undefined {
    const stored = host.history.state?.[historyKey];
    if (
      stored &&
      Number.isInteger(stored.index) &&
      stored.hash === canonical(route)
    )
      return stored.index;
  }
  async function apply(
    hash: string,
    { replace = false, external = false, force = false, cinema }: NavigationOptions & { external?: boolean } = {},
  ) {
    const pending = ++sequence;
    const next: Route = parseRoute(hash);
    const previous = active;
    // A user-created hash entry may inherit the prior history.state.
    const restoredIndex = external ? storedIndex(next) : undefined;
    next.index = restoredIndex ?? (previous ? (previous.index ?? 0) + (replace ? 0 : 1) : 0);
    if (external && restoredIndex === undefined)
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
    await onRoute(next, previous, { restore: restoredIndex !== undefined, cinema });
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
    navigate(hash: string, options: NavigationOptions = {}) {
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
  onRoute(next, previous, { restore, cinema }) {
    clearNotifications();
    if (previous?.tab === 'cinema') leaveCinema(previous.index ?? 0);
    if (next.tab === 'cinema') enterCinema(next.index ?? 0, next.hash || '', restore, cinema);
    route.value = { tab: next.tab, runId: next.runId };
  },
});
export const navigate = (
  hash: string,
  options: Pick<NavigationOptions, 'replace' | 'force'> = {},
): Promise<boolean> => router.navigate(hash, options);
export const visitCinema = (cinema: CinemaDestination): Promise<boolean> => router.navigate('#cinema', { cinema });
export const startRouter = () => router.start();
export const stopRouter = () => router.destroy();
