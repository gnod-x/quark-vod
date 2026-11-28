import { signal } from '@preact/signals';

export const dirtyTabs = signal<string[]>([]);
export function createDirtyRegistry() {
  const entries = new Map<string, boolean | (() => boolean)>();
  const listeners = new Set<() => void>();
  const isDirty = (id?: string): boolean => id
    ? Boolean(typeof entries.get(id) === 'function'
      ? (entries.get(id) as () => boolean)() : entries.get(id))
    : [...entries.keys()].some((key) => isDirty(key));
  const changed = () => { for (const callback of listeners) callback(); };
  return {
    isDirty,
    ids: () => [...entries.keys()].filter(isDirty),
    register(id: string, getter: () => boolean) {
      entries.set(id, getter); changed();
      return () => { entries.delete(id); changed(); };
    },
    set(id: string, value: boolean) { entries.set(id, value); changed(); },
    clear(id?: string) { if (id) entries.delete(id); else entries.clear(); changed(); },
    changed,
    subscribe(callback: () => void) { listeners.add(callback); return () => { listeners.delete(callback); }; },
  };
}
export const dirtyRegistry = createDirtyRegistry();
dirtyRegistry.subscribe(() => { dirtyTabs.value = dirtyRegistry.ids(); });
