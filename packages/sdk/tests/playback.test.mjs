import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createPlayback } from '@quark-vod/sdk';

const fixture = JSON.parse(readFileSync(new URL('../../../contracts/fixtures/v1/selection.json', import.meta.url), 'utf8'));
const { source_ref: source } = fixture.page;
const { operation_id: op, choice_ref: selected } = fixture.intent;

// Test doubles only. No disk writes, network, player, credentials or live API.
function setup() {
  const data = structuredClone(fixture);
  const calls = [];
  const records = new Map();
  const unsent = new Set();
  const journal = {
    async reserve(scope, intent) {
      const key = JSON.stringify([scope, intent.operation_id]);
      const old = records.get(key);
      if (old && old.choice_ref !== intent.choice_ref) return 'conflict';
      if (old && !unsent.delete(key)) return 'existing';
      records.set(key, intent);
      return 'created';
    },
    async markUnsent(scope, intent) {
      unsent.add(JSON.stringify([scope, intent.operation_id]));
    },
    async read(scope, id) { return records.get(JSON.stringify([scope, id])) ?? null; },
    async recent(scope) {
      return [...records.keys()].map(key => JSON.parse(key))
        .filter(([owner]) => scope === owner).map(([, id]) => id).reverse();
    },
  };
  const engine = {
    scope: 'remote/home/profile-1/device-1',
    async capabilities() { return data.capabilities; },
    async listChoices(query) { calls.push(['list', query]); return data.page; },
    async preparePlayback(intent) { calls.push(['submit', intent]); return data.ready; },
    async getOperation(id) { calls.push(['lookup', id]); return data.ready; },
    async openPlayback(target) { calls.push(['open', target]); return data.session; },
  };
  return { data, calls, engine, journal, client: createPlayback(engine, journal) };
}

test('preview is read-only; reordering the display cannot substitute A for B', async () => {
  const { client, calls } = setup();
  const view = await client.preview(source);
  assert.deepEqual(calls, [['list', { source_ref: source, cursor: null }]]);
  view.page.choices.reverse();
  const result = await view.confirm(selected, op);
  assert.deepEqual(calls[1], ['submit', fixture.intent]);
  assert.deepEqual(await result.open(), fixture.session);
  assert.deepEqual(calls[2], ['open', { job_id: fixture.ready.job_id, media_revision: fixture.ready.media_revision }]);
});

test('unsupported contracts and missing exact-choice capability never auto-select', async () => {
  for (const change of [{ contract_version: 2 }, { exact_choice: false }]) {
    const { client, data, calls } = setup();
    Object.assign(data.capabilities, change);
    await assert.rejects(client.preview(source), /exact_choice_unavailable/);
    assert.equal(calls.length, 0);
  }
});

test('one visible row on an incomplete page is not an automatic choice', async () => {
  const { client, data, calls } = setup();
  data.page.choices.pop();
  data.page.inventory_complete = false;
  data.page.choices[0].availability = 'needs_confirmation';
  const view = await client.preview(source);
  await assert.rejects(view.confirm(selected, op), /selection_stale/);
  await assert.rejects(view.confirm(data.page.choices[0].choice_ref, op), /selection_stale/);
  assert.equal(calls.length, 1);
});

test('mixed snapshots and duplicate choice references are rejected', async () => {
  const { client, data } = setup();
  await assert.rejects(client.preview('another-source'), /selection_stale/);
  data.page.choices.push(data.page.choices[0]);
  await assert.rejects(client.preview(source), /selection_stale/);
});

test('a lost response is reconciled by operation ID even after recreating the client', async () => {
  const { client, engine, journal, calls } = setup();
  engine.preparePlayback = async intent => { calls.push(['submit', intent]); throw new Error('offline'); };
  const view = await client.preview(source);
  await assert.rejects(view.confirm(selected, op), /offline/);
  client.dispose();
  const restarted = createPlayback(engine, journal);
  assert.equal((await restarted.recover(op)).state, 'ready');
  engine.getOperation = async () => null;
  assert.equal((await restarted.recover(op)).state, 'unconfirmed');
  assert.deepEqual(calls.map(([name]) => name), ['list', 'submit', 'lookup']);
});

test('double-confirming the same intent submits once; another choice conflicts', async () => {
  const { client, calls, data } = setup();
  const view = await client.preview(source);
  await Promise.all([view.confirm(selected, op), view.confirm(selected, op)]);
  await assert.rejects(view.confirm(data.page.choices[0].choice_ref, op), /operation_conflict/);
  assert.equal(calls.filter(([name]) => name === 'submit').length, 1);
});

test('journal failure prevents submission', async () => {
  const { client, journal, calls } = setup();
  journal.reserve = async () => { throw new Error('storage_full'); };
  const view = await client.preview(source);
  await assert.rejects(view.confirm(selected, op), /storage_full/);
  assert.equal(calls.length, 1);
});

test('saved, preserved, unresolved or failed jobs never expose a player action', async () => {
  for (const state of ['accepted', 'checking', 'saving', 'saved', 'preserved', 'needs_review', 'failed']) {
    const { client, data } = setup();
    data.ready.state = state;
    const result = await (await client.preview(source)).confirm(selected, op);
    assert.equal(result.open, undefined);
  }
});

test('reject jobs for other choices and sessions for replaced media', async () => {
  const { client, data } = setup();
  const view = await client.preview(source);
  data.ready.choice_ref = data.page.choices[0].choice_ref;
  await assert.rejects(view.confirm(selected, op), /operation_conflict/);
  data.ready.choice_ref = selected;
  const result = await client.recover(op);
  data.session.media_revision = 'replacement-C';
  await assert.rejects(result.open(), /target_changed/);
});

test('a new scope cannot inherit an old action; disposal drops late results', async () => {
  const { client, engine, journal, data } = setup();
  const view = await client.preview(source);
  engine.preparePlayback = async () => { client.dispose(); return data.ready; };
  await assert.rejects(view.confirm(selected, op), /scope_changed/);
  await assert.rejects(view.confirm(selected, op), /scope_changed/);
  const local = createPlayback({ ...engine, scope: 'local/device-1' }, journal);
  await assert.rejects(local.recover(op), /unknown_operation/);
});

test('a refreshed preview invalidates old confirmations and late pages within one scope', async () => {
  const { client, calls, engine, data } = setup();
  const previous = await client.preview(source);
  const pending = Promise.withResolvers();
  const started = Promise.withResolvers();
  engine.listChoices = async () => { started.resolve(); return pending.promise; };
  const late = client.preview(source);
  await started.promise;
  engine.listChoices = async () => data.page;
  const current = await client.preview(source);
  pending.resolve(data.page);
  await assert.rejects(late, /selection_stale/);
  await assert.rejects(previous.confirm(selected, op), /selection_stale/);
  assert.deepEqual(await client.recentOperations(), []);
  await current.confirm(selected, op);
  assert.deepEqual(await client.recentOperations(), [op]);
  assert.equal(calls.filter(([name]) => name === 'submit').length, 1);
});

test('refresh during reservation allows one explicit reconfirmation before dispatch', async () => {
  const { client, journal, calls, data } = setup();
  const first = await client.preview(source);
  const reserve = journal.reserve;
  let refreshed;
  journal.reserve = async (...args) => {
    const result = await reserve(...args);
    journal.reserve = reserve;
    refreshed = await client.preview(source);
    return result;
  };
  await assert.rejects(first.confirm(selected, op), /selection_stale/);
  assert.equal(calls.filter(([name]) => name === 'submit').length, 0);
  await assert.rejects(refreshed.confirm(data.page.choices[0].choice_ref, op), /operation_conflict/);
  await Promise.all([refreshed.confirm(selected, op), refreshed.confirm(selected, op)]);
  assert.equal(calls.filter(([name]) => name === 'submit').length, 1);
});

test('late writes remain recoverable but cannot open media over a newer preview', async () => {
  const { client, engine, data, calls } = setup();
  const first = await client.preview(source);
  engine.preparePlayback = async () => { await client.preview(source); return data.ready; };
  await assert.rejects(first.confirm(selected, op), /selection_stale/);
  const recovered = await client.recover(op);
  await client.preview(source);
  await assert.rejects(recovered.open(), /selection_stale/);
  assert.equal(calls.filter(([name]) => name === 'open').length, 0);
  assert.deepEqual(await (await client.recover(op)).open(), data.session);
});
