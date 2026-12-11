import { signal } from '@preact/signals';

type DirtyValue = boolean | (() => boolean);
interface DirtyEntry { value: DirtyValue; page: string }

export const dirtyTabs = signal<string[]>([]);
export function createDirtyRegistry() {
  const entries = new Map<string, DirtyEntry>();
  const listeners = new Set<() => void>();
  const active = (entry: DirtyEntry) => Boolean(typeof entry.value === 'function' ? entry.value() : entry.value);
  const isDirty = (id?: string): boolean => [...entries].some(([key, entry]) =>
    (!id || key === id || entry.page === id) && active(entry));
  const changed = () => { for (const callback of listeners) callback(); };
  return {
    isDirty,
    ids: () => [...entries].filter(([, entry]) => active(entry)).map(([key]) => key),
    pages: () => [...new Set([...entries.values()].filter(active).map(entry => entry.page))],
    register(id: string, getter: () => boolean, page = id) {
      const entry = { value: getter, page };
      entries.set(id, entry); changed();
      return () => { if (entries.get(id) === entry) { entries.delete(id); changed(); } };
    },
    set(id: string, value: boolean, page = id) { entries.set(id, { value, page }); changed(); },
    clear(id?: string) { if (id) entries.delete(id); else entries.clear(); changed(); },
    changed,
    subscribe(callback: () => void) { listeners.add(callback); return () => { listeners.delete(callback); }; },
  };
}
export const dirtyRegistry = createDirtyRegistry();
dirtyRegistry.subscribe(() => { dirtyTabs.value = dirtyRegistry.pages(); });
