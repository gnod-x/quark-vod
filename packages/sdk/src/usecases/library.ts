import { failure } from '../engine/errors.ts';
import { bindScope, type LibraryEngine, type SavedPage } from '../engine/index.ts';
import { isEngineCapabilities, isLibraryPage } from '../engine/validation.ts';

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
    if (expected !== revision) throw failure('library_stale');
  }

  async function load(position: number | string, expected: number): Promise<LibraryView> {
    check(expected);
    const page = typeof position === 'number'
      ? await engine.listSaved(position)
      : await engine.listSavedAfter?.(position);
    check(expected);
    if (!page) throw failure('library_unavailable');
    if (!isLibraryPage(page) || page.next_cursor === position) throw failure('invalid_response');
    if (page.scope !== scope) throw failure('scope_changed');
    if (page.offset !== (typeof position === 'number' ? position : null)) {
      throw failure('library_stale');
    }
    const next = engine.listSavedAfter && page.next_cursor !== undefined
      ? page.next_cursor : page.next_offset;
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
    if (!isEngineCapabilities(caps) || !caps.browse_saved) throw failure('library_unavailable');
    return load(0, expected);
  }

  return { browse, dispose };
}
