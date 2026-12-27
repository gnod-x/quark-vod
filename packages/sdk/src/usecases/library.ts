import { bindScope, type LibraryEngine, type SavedPage } from '../engine/index.ts';

export interface LibraryView {
  readonly items: SavedPage['items'];
  readonly more: (() => Promise<LibraryView>) | null;
}

/**
 * One active view per scope. A refresh supersedes outstanding pages, including
 * their "more" actions. No player entry point is inferred from a library row.
 */
export function createLibrary(engine: LibraryEngine) {
  const { scope, checkScope, dispose } = bindScope(engine);
  let revision = 0;

  function check(expected: number) {
    checkScope();
    if (expected !== revision) throw new Error('library_stale');
  }

  async function load(offset: number, expected: number): Promise<LibraryView> {
    check(expected);
    const page = await engine.listSaved(offset);
    check(expected);
    if (page.scope !== scope) throw new Error('scope_changed');
    if (page.contract_version !== 1 || page.offset !== offset) throw new Error('library_stale');
    const next = page.next_offset;
    return {
      items: page.items,
      more: next === null ? null : () => load(next, expected),
    };
  }

  async function browse() {
    const expected = ++revision;
    check(expected);
    const caps = await engine.capabilities();
    check(expected);
    if (caps.contract_version !== 1 || !caps.browse_saved) throw new Error('library_unavailable');
    return load(0, expected);
  }

  return { browse, dispose };
}
