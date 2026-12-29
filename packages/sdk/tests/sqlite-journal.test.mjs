import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { createPlayback } from '@quark-vod/sdk';
import { database } from './device-database.mjs';

const sample = JSON.parse(readFileSync(new URL('../../../contracts/fixtures/v1/selection.json', import.meta.url), 'utf8'));
const scope = 'remote/test/profile-A/device-A';
const { operation_id: op, choice_ref: choice } = sample.intent;

const pending = { job_id: sample.ready.job_id, media_revision: null };
const target = { ...pending, media_revision: sample.ready.media_revision };

test('v1 upgrade keeps reservations and explicit unsent rights across reopen', async t => {
  const open = database(t);
  const first = await open(db => {
    db.exec(`
      CREATE TABLE client_intents_v1 (
        scope TEXT NOT NULL CHECK (length(scope) > 0),
        operation_id TEXT NOT NULL CHECK (length(operation_id) > 0),
        choice_ref TEXT NOT NULL CHECK (length(choice_ref) > 0),
        PRIMARY KEY (scope, operation_id)
      );
      CREATE TABLE client_unsent_v1 (
        scope TEXT NOT NULL, operation_id TEXT NOT NULL, choice_ref TEXT NOT NULL,
        PRIMARY KEY (scope, operation_id)
      );
    `);
    const insert = db.prepare('INSERT INTO client_intents_v1 VALUES (?, ?, ?)');
    insert.run(scope, op, choice);
    insert.run(scope, 'unsent', choice);
    db.prepare('INSERT INTO client_unsent_v1 VALUES (?, ?, ?)').run(scope, 'unsent', choice);
  });
  assert.equal(await first.journal.reserve(scope, sample.intent), 'existing');
  assert.equal(await first.journal.bind(scope, sample.intent, null), null);
  assert.deepEqual(await first.journal.bind(scope, sample.intent, target), target);
  first.close();
  const { journal } = await open();
  assert.deepEqual(await journal.recent(scope), ['unsent', op]);
  assert.deepEqual(await journal.bind(scope, sample.intent, null), target);
  const unsent = { ...sample.intent, operation_id: 'unsent' };
  assert.equal(await journal.reserve(scope, unsent), 'created');
  assert.equal(await journal.reserve(scope, unsent), 'existing');
});

test('independent connections cannot switch jobs or replace a winning revision', async t => {
  const open = database(t);
  const first = await open();
  const second = await open();
  const bind = (connection, observed) => connection.journal.bind(scope, sample.intent, observed);
  await assert.rejects(bind(first, pending), /journal_invalid/);
  await first.journal.reserve(scope, sample.intent);
  await assert.rejects(second.journal.bind(scope, { ...sample.intent, choice_ref: 'A' }, target), /journal_invalid/);
  assert.deepEqual(await Promise.all([
    bind(first, pending), bind(second, { ...target, job_id: 'different-job' }),
  ]), [pending, pending]);
  assert.deepEqual(await Promise.all([
    bind(second, target), bind(first, { ...target, media_revision: 'different-revision' }),
  ]), [target, target]);
  await assert.rejects(first.journal.markUnsent(scope, sample.intent), /journal_invalid/);
  first.close();
  second.close();
  const third = await open();
  assert.deepEqual(await bind(third, pending), target);
  assert.equal(await third.journal.reserve('other', sample.intent), 'created');
  const other = { job_id: 'other-job', media_revision: 'other-revision' };
  assert.deepEqual(await third.journal.bind('other', sample.intent, other), other);
  assert.deepEqual(await bind(third, null), target);
});

test('damaged persisted fields are rejected on reopen before engine lookup or submission', async t => {
  for (const change of ["job_id=''", "job_id=x'41'", "choice_ref='A'", "media_revision=' '"]) {
    const open = database(t);
    const first = await open();
    await first.journal.reserve(scope, sample.intent);
    await first.journal.bind(scope, sample.intent, target);
    first.db.exec('PRAGMA ignore_check_constraints=ON');
    first.db.exec('UPDATE client_intent_bindings_v1 SET ' + change);
    first.close();
    const { journal } = await open();
    const client = createPlayback({ scope, getOperation: assert.fail }, journal);
    await assert.rejects(client.recover(op), /journal_invalid/);
    await assert.rejects(journal.reserve(scope, sample.intent), /journal_invalid/);
  }
});

test('contradictory or orphaned rows cannot grant another submission or open a session', async t => {
  const open = database(t);
  const first = await open();
  await first.journal.reserve(scope, sample.intent);
  await first.journal.bind(scope, sample.intent, target);
  first.db.prepare('INSERT INTO client_unsent_v1 VALUES (?, ?, ?)').run(scope, op, choice);
  first.close();
  const { db, journal } = await open();
  await assert.rejects(journal.reserve(scope, sample.intent), /journal_invalid/);
  await assert.rejects(journal.bind(scope, sample.intent, target), /journal_invalid/);
  db.exec('DELETE FROM client_intents_v1');
  await assert.rejects(journal.reserve(scope, sample.intent), /journal_invalid/);
  db.exec('DELETE FROM client_intent_bindings_v1');
  await assert.rejects(journal.reserve(scope, sample.intent), /journal_invalid/);
});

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
