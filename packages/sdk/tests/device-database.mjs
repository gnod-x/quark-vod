import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { openIntentJournal } from '@quark-vod/sdk';

export function journalFor(db) {
  return openIntentJournal({
    async run(sql, params) { return db.prepare(sql).run(...params); },
    async all(sql, params) { return db.prepare(sql).all(...params); },
  });
}

// Only the test host knows node:sqlite. Each open gets a separate connection.
export function database(t) {
  const directory = mkdtempSync(join(tmpdir(), 'quark-vod-journal-'));
  const connections = new Set();
  t.after(() => {
    for (const db of connections) db.close();
    rmSync(directory, { recursive: true, force: true });
  });
  return async initialize => {
    const db = new DatabaseSync(join(directory, 'client.sqlite'));
    connections.add(db);
    initialize?.(db);
    const journal = await journalFor(db);
    return { db, journal, close() { db.close(); connections.delete(db); } };
  };
}
