import type { VodEngine } from '../../../../contracts/v1/engine.ts';

// Keep the version choice here, not in each application or adapter.
export type * from '../../../../contracts/v1/engine.ts';

/** A view belongs to one binding. Disposing it cannot undo an accepted operation. */
export function bindScope(engine: VodEngine) {
  const { scope } = engine;
  let active = true;
  function checkScope() {
    if (!active || !scope || engine.scope !== scope) throw new Error('scope_changed');
  }
  return { scope, checkScope, dispose() { active = false; } };
}
