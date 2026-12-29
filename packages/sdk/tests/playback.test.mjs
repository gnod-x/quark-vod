import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createPlayback } from '@quark-vod/sdk';
import { database } from './device-database.mjs';

const fixture = JSON.parse(readFileSync(new URL('../../../contracts/fixtures/v1/selection.json', import.meta.url), 'utf8'));
const { source_ref: source } = fixture.page;
const { operation_id: op, choice_ref: selected } = fixture.intent;
const jobIdentity = { ...fixture.intent, job_id: fixture.ready.job_id };

// Synthetic engine, production journal, separate on-disk database per scenario.
async function setup(t) {
  const data = structuredClone(fixture);
  const calls = [];
  const open = database(t);
  let connection = await open();
  const engine = {
    scope: 'remote/home/profile-1/device-1',
    async capabilities() { return data.capabilities; },
    async listChoices(query) { calls.push(['list', query]); return data.page; },
    async preparePlayback(intent) { calls.push(['submit', intent]); return data.ready; },
    async getOperation(id) { calls.push(['lookup', id]); return data.ready; },
    async openPlayback(target) { calls.push(['open', target]); return data.session; },
  };
  let client = createPlayback(engine, connection.journal);
  async function restart() {
    client.dispose();
    connection.close();
    connection = await open();
    client = createPlayback(engine, connection.journal);
    return client;
  }
  return { data, calls, engine, client, restart, ...connection };
}

test('preview is read-only; reordering the display cannot substitute A for B', async t => {
  const { client, calls } = await setup(t);
  const view = await client.preview(source);
  assert.deepEqual(calls, [['list', { source_ref: source, cursor: null }]]);
  view.page.choices.reverse();
  const result = await view.confirm(selected, op);
  assert.deepEqual(calls[1], ['submit', fixture.intent]);
  assert.deepEqual(await result.open(), fixture.session);
  assert.deepEqual(calls[2], ['open', { job_id: fixture.ready.job_id, media_revision: fixture.ready.media_revision }]);
});

test('unsupported contracts and missing exact-choice capability never auto-select', async t => {
  for (const change of [{ contract_version: 2 }, { exact_choice: false }]) {
    const { client, data, calls } = await setup(t);
    Object.assign(data.capabilities, change);
    await assert.rejects(client.preview(source), /exact_choice_unavailable/);
    assert.equal(calls.length, 0);
  }
});

test('one visible row on an incomplete page is not an automatic choice', async t => {
  const { client, data, calls } = await setup(t);
  data.page.choices.pop();
  data.page.inventory_complete = false;
  data.page.choices[0].availability = 'needs_confirmation';
  const view = await client.preview(source);
  await assert.rejects(view.confirm(selected, op), /selection_stale/);
  await assert.rejects(view.confirm(data.page.choices[0].choice_ref, op), /selection_stale/);
  assert.equal(calls.length, 1);
});

test('mixed snapshots and duplicate choice references are rejected', async t => {
  const { client, data } = await setup(t);
  await assert.rejects(client.preview('another-source'), /selection_stale/);
  data.page.choices.push(data.page.choices[0]);
  await assert.rejects(client.preview(source), /selection_stale/);
});

test('a lost response is reconciled by operation ID even after recreating the client', async t => {
  const { client, engine, restart, calls } = await setup(t);
  engine.preparePlayback = async intent => { calls.push(['submit', intent]); throw new Error('offline'); };
  const view = await client.preview(source);
  await assert.rejects(view.confirm(selected, op), /offline/);
  const restarted = await restart();
  assert.equal((await restarted.recover(op)).state, 'ready');
  engine.getOperation = async () => null;
  await assert.rejects(restarted.recover(op), /operation_conflict/);
  assert.deepEqual(calls.map(([name]) => name), ['list', 'submit', 'lookup']);
});

test('saving → restart → ready → restart opens only the original revision', async t => {
  const { client, engine, restart, calls } = await setup(t);
  engine.preparePlayback = async intent => ({ ...intent, job_id: fixture.ready.job_id, state: 'saving' });
  const result = await (await client.preview(source)).confirm(selected, op);
  assert.equal(result.state, 'saving');
  assert.equal(result.open, undefined);
  const second = await restart();
  const lookup = engine.getOperation;
  engine.getOperation = async () => null;
  await assert.rejects(second.recover(op), /operation_conflict/);
  engine.getOperation = async () => ({ ...fixture.ready, job_id: 'substitute' });
  await assert.rejects(second.recover(op), /operation_conflict/);
  engine.getOperation = lookup;
  assert.equal((await second.recover(op)).state, 'ready');
  const third = await restart();
  assert.deepEqual(await (await third.recover(op)).open(), fixture.session);
  assert.deepEqual(calls.map(([action]) => action), ['list', 'lookup', 'lookup', 'open']);
});

test('a confirmed ready target survives restarts, failed lookups and terminal results', async t => {
  const { client, engine, restart, calls } = await setup(t);
  await (await client.preview(source)).confirm(selected, op);
  const second = await restart();
  const lookup = engine.getOperation;
  for (const response of [null, { ...fixture.ready, job_id: 'replaced' }]) {
    engine.getOperation = async () => response;
    await assert.rejects(second.recover(op), /operation_conflict/);
  }
  for (const response of [
    ...['replacement', undefined, '  '].map(media_revision => ({ ...fixture.ready, media_revision })),
    ...['accepted', 'checking', 'saving', 'saved'].map(state => ({ ...jobIdentity, state })),
  ]) {
    engine.getOperation = async () => response;
    await assert.rejects(second.recover(op), /target_changed/);
  }
  for (const state of ['preserved', 'needs_review', 'failed']) {
    engine.getOperation = async () => ({ ...fixture.intent, job_id: fixture.ready.job_id, state, reason: 'lost' });
    const result = await second.recover(op);
    assert.equal(result.state, state);
    assert.equal(result.open, undefined);
  }
  assert.deepEqual(calls.map(([action]) => action), ['list', 'submit']);
  const third = await restart();
  engine.getOperation = async () => ({ ...fixture.ready, media_revision: 'replacement' });
  await assert.rejects(third.recover(op), /target_changed/);
  engine.getOperation = lookup;
  assert.deepEqual(await (await third.recover(op)).open(), fixture.session);
});

test('invalid identities never bind; a missing first ready revision still pins the known job', async t => {
  for (const fields of [{ job_id: ' ' }, { job_id: 1 }, { operation_id: 'other' }, { choice_ref: 'A' }]) {
    const { client, engine, journal } = await setup(t);
    engine.preparePlayback = async () => ({ ...fixture.ready, ...fields });
    await assert.rejects((await client.preview(source)).confirm(selected, op), /operation_conflict/);
    assert.equal(await journal.bind(engine.scope, fixture.intent, null), null);
  }
  const { client, engine, restart } = await setup(t);
  engine.preparePlayback = async () => ({ ...fixture.ready, media_revision: '' });
  await assert.rejects((await client.preview(source)).confirm(selected, op), /target_changed/);
  engine.getOperation = async () => ({ ...fixture.ready, job_id: 'other' });
  await assert.rejects((await restart()).recover(op), /operation_conflict/);
});

test('disk write or read failure and absent binding confirmation cannot grant open', async t => {
  const { client, engine, db, journal, calls } = await setup(t);
  engine.preparePlayback = async () => {
    db.exec('PRAGMA query_only = ON');
    return fixture.ready;
  };
  await assert.rejects((await client.preview(source)).confirm(selected, op), /journal_invalid/);
  await assert.rejects(client.recover(op), /journal_invalid/);
  db.exec('PRAGMA query_only = OFF');
  for (const damaged of [null, { job_id: '', media_revision: 'bad' }, { job_id: 'x', media_revision: '' }]) {
    journal.bind = async () => damaged;
    await assert.rejects(client.recover(op), /journal_invalid/);
  }
  db.exec('DROP TABLE client_intent_bindings_v1');
  await assert.rejects(client.recover(op), /journal_invalid/);
  assert.equal(calls.some(([action]) => action === 'open'), false);
});

test('refresh and logout during binding discard both prepare and recovery results', async t => {
  for (const recover of [false, true]) {
    const { client, journal, calls, engine } = await setup(t);
    const bind = journal.bind;
    journal.bind = async (...args) => {
      const bound = await bind(...args);
      if (recover) client.dispose();
      else await client.preview(source);
      return bound;
    };
    if (recover) {
      await journal.reserve(engine.scope, fixture.intent);
      await assert.rejects(client.recover(op), /scope_changed/);
    } else {
      await assert.rejects((await client.preview(source)).confirm(selected, op), /selection_stale/);
    }
    assert.equal(calls.some(([action]) => action === 'open'), false);
  }
});

test('a late lookup checks the latest commitment even when the engine returns null', async t => {
  for (const [response, message] of [
    [null, 'operation_conflict'],
    [{ ...fixture.ready, job_id: 'other' }, 'operation_conflict'],
    [{ ...fixture.ready, media_revision: 'other' }, 'target_changed'],
  ]) {
    const { client, engine } = await setup(t);
    const sent = Promise.withResolvers();
    const lookup = Promise.withResolvers();
    const receipt = Promise.withResolvers();
    const delayed = Promise.withResolvers();
    engine.preparePlayback = async () => { sent.resolve(); return receipt.promise; };
    engine.getOperation = async () => { lookup.resolve(); return delayed.promise; };
    const submitted = (await client.preview(source)).confirm(selected, op);
    await sent.promise;
    const pending = client.recover(op);
    await lookup.promise;
    receipt.resolve(fixture.ready);
    assert.equal((await submitted).state, 'ready');
    delayed.resolve(response);
    await assert.rejects(pending, { message });
  }
});

test('a late prepare response cannot supersede the job already committed by recovery', async t => {
  const { client, engine } = await setup(t);
  const sent = Promise.withResolvers();
  const receipt = Promise.withResolvers();
  engine.preparePlayback = async () => { sent.resolve(); return receipt.promise; };
  const submitted = (await client.preview(source)).confirm(selected, op);
  await sent.promise;
  assert.equal((await client.recover(op)).state, 'ready');
  receipt.resolve({ ...fixture.ready, job_id: 'other' });
  await assert.rejects(submitted, /operation_conflict/);
  assert.deepEqual(await (await client.recover(op)).open(), fixture.session);
});

test('double-confirming the same intent submits once; another choice conflicts', async t => {
  const { client, calls, data } = await setup(t);
  const view = await client.preview(source);
  await Promise.all([view.confirm(selected, op), view.confirm(selected, op)]);
  await assert.rejects(view.confirm(data.page.choices[0].choice_ref, op), /operation_conflict/);
  assert.equal(calls.filter(([name]) => name === 'submit').length, 1);
});

test('journal failure prevents submission', async t => {
  const { client, journal, calls } = await setup(t);
  journal.reserve = async () => { throw new Error('storage_full'); };
  const view = await client.preview(source);
  await assert.rejects(view.confirm(selected, op), /storage_full/);
  assert.equal(calls.length, 1);
});

test('saved, preserved, unresolved or failed jobs never expose a player action', async t => {
  for (const state of ['accepted', 'checking', 'saving', 'saved', 'preserved', 'needs_review', 'failed']) {
    const { client, data } = await setup(t);
    data.ready = { ...jobIdentity, state };
    if (['preserved', 'needs_review', 'failed'].includes(state)) data.ready.reason = 'lost';
    const result = await (await client.preview(source)).confirm(selected, op);
    assert.equal(result.state, state);
    assert.equal(result.open, undefined);
  }
});

test('malformed job states and fields never reach bind on submission or recovery', async t => {
  const { client, journal, engine } = await setup(t);
  const view = await client.preview(source);
  const invalid = [
    undefined, [], 0, 'job', jobIdentity,
    ...['unknown', 'READY', '', null, 1, ['ready']].map(state => ({ ...jobIdentity, state })),
    { ...fixture.ready, reason: 'lost' }, { ...fixture.ready, path: '/private' },
    { ...fixture.ready, state: 'saving' }, { ...jobIdentity, state: 'saved', reason: '' },
    ...['preserved', 'needs_review', 'failed'].flatMap(state => [
      { ...jobIdentity, state },
      ...['', '  ', '\t', '\u3000', 1, false, {}, null, 'x/y', 'x'.repeat(257)]
        .map(reason => ({ ...jobIdentity, state, reason })),
    ]),
  ];
  let binds = 0;
  const bind = journal.bind;
  journal.bind = async (...args) => { binds++; return bind(...args); };
  for (const [index, job] of [null, ...invalid].entries()) {
    const operation_id = op + '-' + index;
    const response = job && typeof job === 'object' && !Array.isArray(job) ? { ...job, operation_id } : job;
    engine.preparePlayback = engine.getOperation = async () => response;
    await assert.rejects(view.confirm(selected, operation_id), { message: 'invalid_response' });
    if (job !== null) await assert.rejects(client.recover(operation_id), { message: 'invalid_response' });
    assert.equal(binds, 0);
  }
  engine.getOperation = async () => null;
  assert.equal((await client.recover(op + '-0')).state, 'unconfirmed');
  assert.equal(binds, 1);
});

test('a malformed first ready revision pins only the job across restart', async t => {
  for (const media_revision of [undefined, null, '   ', 12, {}, '/private', 'x'.repeat(129)]) {
    const { client, engine, journal, restart } = await setup(t);
    engine.preparePlayback = async () => ({ ...fixture.ready, media_revision });
    await assert.rejects((await client.preview(source)).confirm(selected, op), /target_changed/);
    assert.deepEqual(await journal.bind(engine.scope, fixture.intent, null),
      { job_id: jobIdentity.job_id, media_revision: null });
    const second = await restart();
    engine.getOperation = async () => ({ ...fixture.ready, job_id: 'another' });
    await assert.rejects(second.recover(op), /operation_conflict/);
    engine.getOperation = async () => fixture.ready;
    assert.equal((await second.recover(op)).state, 'ready');
  }
});

test('reject jobs for other choices and sessions for replaced media', async t => {
  const { client, data } = await setup(t);
  const view = await client.preview(source);
  data.ready.choice_ref = data.page.choices[0].choice_ref;
  await assert.rejects(view.confirm(selected, op), /operation_conflict/);
  data.ready.choice_ref = selected;
  const result = await client.recover(op);
  data.session.media_revision = 'replacement-C';
  await assert.rejects(result.open(), /target_changed/);
});

test('untrusted choice pages, cursors and sessions cannot grant access or leak extra data', async t => {
  const { client, data, calls } = await setup(t);
  await assert.rejects(client.preview(source, '/private'), /invalid_cursor/);
  assert.equal(calls.length, 0);
  for (const change of [
    { has_more: true }, { inventory_complete: 'true' }, { path: '/private' },
    { has_more: true, next_cursor: 'cursor_2' },
    { choices: [{ ...fixture.page.choices[1], display_name: 'x/y' }] },
  ]) {
    data.page = { ...fixture.page, ...change };
    await assert.rejects(client.preview(source, 'cursor_2'), /selection_stale/);
  }
  data.page = fixture.page;
  const view = await client.preview(source);
  await assert.rejects(view.confirm(selected, 'bad/id'), /invalid_operation/);
  assert.deepEqual(await client.recentOperations(), []);
  const result = await view.confirm(selected, op);
  for (const session of [null, { ...fixture.session, session_ref: 'x/y' }, { ...fixture.session, url: 'private' }]) {
    data.session = session;
    await assert.rejects(result.open(), /target_changed/);
  }
});

test('a new scope cannot inherit an old action; disposal drops late results', async t => {
  const { client, engine, journal, data } = await setup(t);
  const view = await client.preview(source);
  engine.preparePlayback = async () => { client.dispose(); return data.ready; };
  await assert.rejects(view.confirm(selected, op), /scope_changed/);
  assert.equal(await journal.bind(engine.scope, fixture.intent, null), null);
  await assert.rejects(view.confirm(selected, op), /scope_changed/);
  const local = createPlayback({ ...engine, scope: 'local/device-1' }, journal);
  await assert.rejects(local.recover(op), /unknown_operation/);
});

test('a refreshed preview invalidates old confirmations and late pages within one scope', async t => {
  const { client, calls, engine, data } = await setup(t);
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

test('refresh during reservation allows one explicit reconfirmation before dispatch', async t => {
  const { client, journal, calls, data } = await setup(t);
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

test('late writes remain recoverable but cannot open media over a newer preview', async t => {
  const { client, engine, data, calls, journal } = await setup(t);
  const first = await client.preview(source);
  engine.preparePlayback = async () => { await client.preview(source); return data.ready; };
  await assert.rejects(first.confirm(selected, op), /selection_stale/);
  assert.equal(await journal.bind(engine.scope, fixture.intent, null), null);
  const recovered = await client.recover(op);
  await client.preview(source);
  await assert.rejects(recovered.open(), /selection_stale/);
  assert.equal(calls.filter(([name]) => name === 'open').length, 0);
  assert.deepEqual(await (await client.recover(op)).open(), data.session);
});
