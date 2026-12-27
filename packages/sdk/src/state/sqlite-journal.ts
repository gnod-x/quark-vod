import type { DeviceDatabase, IntentJournal } from '../ports/storage.ts';

/**
 * The device owns this database, not the service. Keep the unique key even
 * when the network request failed: absence of a reply is not a rollback.
 */
export async function openIntentJournal(db: DeviceDatabase): Promise<IntentJournal> {
  await db.run(`CREATE TABLE IF NOT EXISTS client_intents_v1 (
    scope TEXT NOT NULL CHECK (length(scope) > 0),
    operation_id TEXT NOT NULL CHECK (length(operation_id) > 0),
    choice_ref TEXT NOT NULL CHECK (length(choice_ref) > 0),
    PRIMARY KEY (scope, operation_id)
  )`, []);
  // Existing v1 rows are query-only unless their owner explicitly recorded
  // cancellation before dispatch. Never infer this from a missing response.
  await db.run(`CREATE TABLE IF NOT EXISTS client_unsent_v1 (
    scope TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    choice_ref TEXT NOT NULL,
    PRIMARY KEY (scope, operation_id)
  )`, []);

  async function read(scope: string, operationId: string) {
    const rows = await db.all(
      'SELECT choice_ref FROM client_intents_v1 WHERE scope = ? AND operation_id = ?',
      [scope, operationId],
    );
    if (!rows.length) return null;
    const choice = rows[0].choice_ref;
    if (rows.length !== 1 || typeof choice !== 'string' || !choice) throw new Error('journal_invalid');
    return { operation_id: operationId, choice_ref: choice };
  }

  return {
    read,
    async reserve(scope, intent) {
      const { operation_id, choice_ref } = intent;
      const { changes } = await db.run(
        `INSERT INTO client_intents_v1 (scope, operation_id, choice_ref) VALUES (?, ?, ?)
         ON CONFLICT (scope, operation_id) DO NOTHING`,
        [scope, operation_id, choice_ref],
      );
      if (changes === 1) return 'created';
      if (changes !== 0) throw new Error('journal_invalid');
      const existing = await read(scope, operation_id);
      if (!existing) throw new Error('journal_invalid');
      if (existing.choice_ref !== choice_ref) return 'conflict';
      // A single committed DELETE grants at most one connection the retry.
      const claimed = await db.run(
        'DELETE FROM client_unsent_v1 WHERE scope = ? AND operation_id = ? AND choice_ref = ?',
        [scope, operation_id, choice_ref],
      );
      if (claimed.changes === 1) return 'created';
      if (claimed.changes !== 0) throw new Error('journal_invalid');
      return 'existing';
    },
    async markUnsent(scope, { operation_id, choice_ref }) {
      const { changes } = await db.run(
        `INSERT INTO client_unsent_v1 (scope, operation_id, choice_ref)
         SELECT scope, operation_id, choice_ref FROM client_intents_v1
         WHERE scope = ? AND operation_id = ? AND choice_ref = ?`,
        [scope, operation_id, choice_ref],
      );
      if (changes !== 1) throw new Error('journal_invalid');
    },
    async recent(scope) {
      const rows = await db.all(
        'SELECT operation_id FROM client_intents_v1 WHERE scope = ? ORDER BY rowid DESC LIMIT 50',
        [scope],
      );
      return rows.map(({ operation_id }) => {
        if (typeof operation_id !== 'string' || !operation_id) throw new Error('journal_invalid');
        return operation_id;
      });
    },
  };
}
