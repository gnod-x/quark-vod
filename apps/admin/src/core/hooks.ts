import { useEffect, useLayoutEffect, useMemo } from 'preact/hooks';
import { api } from './http';
import { combineSignals, createSequence, staleSession } from './sequence';
import { dirtyRegistry } from '../state/dirty';

export type PageRequestOptions = RequestInit & { sequenceKey?: string };
export type Requester = <T>(path: string, options?: PageRequestOptions) => Promise<T>;
export function createPageScope(client: typeof api = api) {
  let active = true;
  let generation = 0;
  const sequences = new Map<string, ReturnType<typeof createSequence>>();
  const invalidate = () => {
    generation++;
    for (const item of sequences.values()) item.invalidate();
    sequences.clear();
  };
  const request: Requester = async <T>(path: string, options: PageRequestOptions = {}) => {
    if (!active) throw staleSession();
    const current = generation;
    const key = options.sequenceKey || (options.method || 'GET') + ':' + path.split('?')[0];
    const sequence = sequences.get(key) ?? createSequence();
    sequences.set(key, sequence);
    const next = sequence.next();
    const { sequenceKey: _sequenceKey, ...fetchOptions } = options;
    const controller = combineSignals([options.signal, next.signal]);
    try {
      const data = await client<T>(path, { ...fetchOptions, signal: controller.signal });
      if (!active || current !== generation || !next.current()) throw staleSession();
      return data;
    } catch (error) {
      if (!active || current !== generation || !next.current()) throw staleSession();
      throw error;
    } finally { controller.abort(); }
  };
  return {
    request,
    enter() { active = true; },
    leave() { active = false; invalidate(); },
    reset() { active = false; invalidate(); },
    get active() { return active; },
    get generation() { return generation; },
  };
}
export function usePageScope(): { request: Requester } {
  const scope = useMemo(() => createPageScope(), []);
  useEffect(() => { scope.enter(); return () => scope.leave(); }, [scope]);
  return scope;
}
export function useDirty(id: string, dirty: boolean, page = id): void {
  useLayoutEffect(() => { dirtyRegistry.set(id, dirty, page); return () => dirtyRegistry.clear(id); }, [id, dirty, page]);
}
