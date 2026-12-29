import { failure } from '../engine/errors.ts';
import type { DeviceDatabase, IntentBinding, IntentJournal } from '../ports/storage.ts';

function nonempty(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0;
}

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

  await db.run(`CREATE TABLE IF NOT EXISTS client_intent_bindings_v1 (
    scope TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    choice_ref TEXT NOT NULL CHECK (length(trim(choice_ref)) > 0),
    job_id TEXT NOT NULL CHECK (length(trim(job_id)) > 0),
    media_revision TEXT CHECK (media_revision IS NULL OR length(trim(media_revision)) > 0),
    PRIMARY KEY (scope, operation_id)
  )`, []);

  async function record(scope: string, operationId: string) {
    const rows = await db.all(
      `SELECT i.choice_ref, b.choice_ref AS bound_choice, b.job_id, b.media_revision,
              b.operation_id AS bound_id, u.choice_ref AS unsent_choice
       FROM client_intents_v1 i
       LEFT JOIN client_intent_bindings_v1 b USING (scope, operation_id)
       LEFT JOIN client_unsent_v1 u USING (scope, operation_id)
       WHERE i.scope = ? AND i.operation_id = ?`,
      [scope, operationId],
    );
    if (!rows.length) return null;
    const { choice_ref, bound_id, bound_choice, job_id, media_revision, unsent_choice } = rows[0];
    if (rows.length !== 1 || !nonempty(choice_ref) ||
        (unsent_choice !== null && (unsent_choice !== choice_ref || bound_id !== null))) {
      throw failure('journal_invalid');
    }
    let binding: IntentBinding | null = null;
    if (bound_id !== null) {
      if (bound_id !== operationId || choice_ref !== bound_choice || !nonempty(job_id) ||
          (media_revision !== null && !nonempty(media_revision))) throw failure('journal_invalid');
      binding = { job_id, media_revision };
    }
    return { intent: { operation_id: operationId, choice_ref }, binding };
  }

  return {
    async read(scope, operationId) {
      return (await record(scope, operationId))?.intent ?? null;
    },
    async bind(scope, { operation_id, choice_ref }, observed) {
      if (observed !== null) {
        const { job_id, media_revision } = observed;
        if (!nonempty(job_id) || (media_revision !== null && !nonempty(media_revision))) {
          throw failure('journal_invalid');
        }
        // One statement decides both races, even across connections. Only the
        // winning job can fill an empty revision; a losing writer reads it back.
        const { changes } = await db.run(
          `INSERT INTO client_intent_bindings_v1 AS b (scope, operation_id, choice_ref, job_id, media_revision)
           SELECT scope, operation_id, choice_ref, ?, NULLIF(?, '') FROM client_intents_v1 i
           WHERE scope = ? AND operation_id = ? AND choice_ref = ?
             AND NOT EXISTS (SELECT 1 FROM client_unsent_v1 u
                             WHERE u.scope = i.scope AND u.operation_id = i.operation_id)
           ON CONFLICT (scope, operation_id) DO UPDATE SET media_revision = excluded.media_revision
           WHERE b.choice_ref = excluded.choice_ref AND b.job_id = excluded.job_id
             AND b.media_revision IS NULL AND excluded.media_revision IS NOT NULL`,
          [job_id, media_revision ?? '', scope, operation_id, choice_ref],
        );
        if (changes !== 0 && changes !== 1) throw failure('journal_invalid');
      }
      const stored = await record(scope, operation_id);
      if (!stored || stored.intent.choice_ref !== choice_ref || (observed && !stored.binding)) {
        throw failure('journal_invalid');
      }
      return stored.binding;
    },
    async reserve(scope, intent) {
      const { operation_id, choice_ref } = intent;
      // An orphaned binding or unsent marker is never a fresh submission right.
      const { changes } = await db.run(
        `INSERT INTO client_intents_v1 (scope, operation_id, choice_ref)
         SELECT ?, ?, ? WHERE NOT EXISTS (
           SELECT 1 FROM client_intent_bindings_v1 WHERE scope = ? AND operation_id = ?)
         AND NOT EXISTS (SELECT 1 FROM client_unsent_v1 WHERE scope = ? AND operation_id = ?)
         ON CONFLICT (scope, operation_id) DO NOTHING`,
        [scope, operation_id, choice_ref, scope, operation_id, scope, operation_id],
      );
      if (changes === 1) return 'created';
      if (changes !== 0) throw failure('journal_invalid');
      const existing = await record(scope, operation_id);
      if (!existing) throw failure('journal_invalid');
      if (existing.intent.choice_ref !== choice_ref) return 'conflict';
      if (existing.binding) return 'existing';
      // A single committed DELETE grants at most one connection the retry.
      const claimed = await db.run(
        'DELETE FROM client_unsent_v1 WHERE scope = ? AND operation_id = ? AND choice_ref = ?',
        [scope, operation_id, choice_ref],
      );
      if (claimed.changes === 1) return 'created';
      if (claimed.changes !== 0) throw failure('journal_invalid');
      return 'existing';
    },
    async markUnsent(scope, { operation_id, choice_ref }) {
      const { changes } = await db.run(
        `INSERT INTO client_unsent_v1 (scope, operation_id, choice_ref)
         SELECT scope, operation_id, choice_ref FROM client_intents_v1 i
         WHERE scope = ? AND operation_id = ? AND choice_ref = ?
           AND NOT EXISTS (SELECT 1 FROM client_intent_bindings_v1 b
                           WHERE b.scope = i.scope AND b.operation_id = i.operation_id)`,
        [scope, operation_id, choice_ref],
      );
      if (changes !== 1) throw failure('journal_invalid');
    },
    async recent(scope) {
      const rows = await db.all(
        'SELECT operation_id FROM client_intents_v1 WHERE scope = ? ORDER BY rowid DESC LIMIT 50',
        [scope],
      );
      return rows.map(({ operation_id }) => {
        if (!nonempty(operation_id)) throw failure('journal_invalid');
        return operation_id;
      });
    },
  };
}
