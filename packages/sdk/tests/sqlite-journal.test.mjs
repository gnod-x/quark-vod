import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { test } from 'node:test';
import { createPlayback, openIntentJournal } from '@quark-vod/sdk';

const sample = JSON.parse(readFileSync(new URL('../../../contracts/fixtures/v1/selection.json', import.meta.url), 'utf8'));
const scope = 'remote/test/profile-A/device-A';
const { operation_id: op, choice_ref: choice } = sample.intent;

// Only this test host knows node:sqlite. Exercise the production SQL on disk.
function database(t) {
  const directory = mkdtempSync(join(tmpdir(), 'quark-vod-journal-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  return async () => {
    const db = new DatabaseSync(join(directory, 'client.sqlite'));
    const journal = await openIntentJournal({
      async run(sql, params) { return db.prepare(sql).run(...params); },
      async all(sql, params) { return db.prepare(sql).all(...params); },
    });
    return { journal, close: () => db.close() };
  };
}

test('two independent connections reserve once; another binding can reuse the ID', async t => {
  const open = database(t);
  const first = await open();
  const second = await open();
  const results = await Promise.all([first, second].map(c => c.journal.reserve(scope, sample.intent)));
  assert.deepEqual(results.sort(), ['created', 'existing']);
  const other = { ...sample.intent, choice_ref: 'A' };
  assert.equal(await second.journal.reserve(scope, other), 'conflict');
  assert.equal(await second.journal.read('local', op), null);
  assert.equal(await second.journal.reserve('local', other), 'created');
  assert.deepEqual(await first.journal.read(scope, op), sample.intent);
  assert.deepEqual(await first.journal.read('local', op), other);
  first.close();
  second.close();
});

test('only an explicitly unsent reservation can be reclaimed once across connections', async t => {
  const open = database(t);
  const original = await open();
  assert.equal(await original.journal.reserve(scope, sample.intent), 'created');
  await original.journal.markUnsent(scope, sample.intent);
  original.close();
  const first = await open();
  const second = await open();
  assert.equal(await first.journal.reserve(scope, { ...sample.intent, choice_ref: 'A' }), 'conflict');
  const results = await Promise.all([first, second].map(c => c.journal.reserve(scope, sample.intent)));
  assert.deepEqual(results.sort(), ['created', 'existing']);
  assert.equal(await second.journal.reserve(scope, sample.intent), 'existing');
  first.close();
  second.close();
});

test('lost reply → close SQLite → reopen → discover and reconcile without replaying the write', async t => {
  const open = database(t);
  let submissions = 0;
  const engine = {
    scope,
    async capabilities() { return sample.capabilities; },
    async listChoices() { return sample.page; },
    async preparePlayback() { submissions++; throw new Error('response_lost'); },
    async getOperation(id) { assert.equal(id, op); return null; },
  };
  const first = await open();
  const original = createPlayback(engine, first.journal);
  const view = await original.preview(sample.page.source_ref);
  await assert.rejects(view.confirm(choice, op), /response_lost/);
  original.dispose();
  first.close();
  const second = await open();
  const restarted = createPlayback(engine, second.journal);
  assert.deepEqual(await restarted.recentOperations(), [op]);
  assert.equal((await restarted.recover(op)).state, 'unconfirmed');
  engine.getOperation = async () => sample.ready;
  const again = await restarted.preview(sample.page.source_ref);
  assert.equal((await again.confirm(choice, op)).state, 'ready');
  assert.equal(submissions, 1);
  second.close();
});

test('storage rejects malformed writes, handles quoted IDs and never purges older reservations', async t => {
  const { journal, close } = await database(t)();
  await assert.rejects(journal.reserve('', sample.intent));
  await assert.rejects(journal.reserve(scope, { operation_id: op, choice_ref: '' }));
  assert.deepEqual(await journal.recent(scope), []);
  const quoted = { operation_id: "an ' id", choice_ref: "B'B" };
  await journal.reserve(scope, quoted);
  for (let i = 0; i < 51; i++) {
    await journal.reserve(scope, { ...sample.intent, operation_id: String(i) });
  }
  const latest = await journal.recent(scope);
  assert.equal(latest.length, 50);
  assert.equal(latest[0], '50');
  assert.deepEqual(await journal.read(scope, quoted.operation_id), quoted);
  close();
});
