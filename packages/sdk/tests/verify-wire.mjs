// Executed by tests/contracts/test_client_api.py against real, isolated FastAPI responses.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { connectRemoteLibrary, createLibrary, createPlayback } from '@quark-vod/sdk';
import {
  isContractError, isDeviceCapabilities, isDeviceErrorResponse, isLibraryPage,
} from '../src/engine/validation.ts';
import { cases } from './contract-cases.mjs';
import { journalFor } from './device-database.mjs';

const { responses: captured, errors, decisions } = JSON.parse(readFileSync(0, 'utf8'));
// Compare every named case with the independent Python and Draft 2020-12 decisions.
assert.deepEqual(Object.fromEntries(cases.map(({ key, check, value }) => [key, check(value)])), decisions);
const responses = new Map(Object.entries(captured));
const capabilities = captured['/api/client/v1/capabilities'];
assert.ok(isDeviceCapabilities(capabilities.body));
for (const [path, { body }] of responses) {
  if (path.includes('/library?')) assert.ok(isLibraryPage(body));
}
const engine = await connectRemoteLibrary(async path => {
  assert.ok(responses.has(path), 'unexpected or duplicate request');
  const { status, body } = responses.get(path);
  responses.delete(path);
  return { status, async json() { return body; } };
});
const view = await createLibrary(engine).browse();
assert.deepEqual(view.items.slice(0, 2).map(row => [row.title, row.season, row.episode, row.spec.dynamic_range.value]),
  [['示例剧', 1, 3, 'hdr10+'], ['示例剧', 1, 3, 'sdr']]);
const second = await view.more();
const last = await second.more();
assert.equal(last.more, null);
assert.deepEqual([view, second, last].map(page => page.items.length), [50, 50, 2]);
const rows = [...view.items, ...second.items, ...last.items];
assert.equal(new Set(rows.map(row => row.entry_ref)).size, 102);
assert.deepEqual(rows.slice(2).map(row => row.size_bytes), Array.from({ length: 100 }, (_, i) => 100 - i));
const legacy = await engine.listSaved(50);
assert.equal(legacy.offset, 50);
assert.equal(legacy.next_offset, 100);
assert.equal(typeof legacy.next_cursor, 'string');
assert.deepEqual(second.items, legacy.items);
assert.equal(responses.size, 0);
const flags = await engine.capabilities();
assert.equal(flags.exact_choice, false);

const classified = [];
assert.equal(errors.length, 4);
for (const { path, status, body, error } of errors) {
  assert.ok(isDeviceErrorResponse(body));
  assert.ok(isContractError(error));
  assert.equal(body.detail, error.code);
  let reads = 0;
  const request = async url => {
    if (url !== path) return { ...capabilities, json: async () => capabilities.body };
    reads++;
    return { status, json: assert.fail };
  };
  await assert.rejects(async () => {
    const device = await connectRemoteLibrary(request);
    if (path.includes('?cursor=')) return device.listSavedAfter(path.split('=')[1]);
    if (path.includes('?offset=')) return device.listSaved(Number(path.split('=')[1]));
    assert.fail('expected capabilities to fail');
  }, failure => {
    assert.equal(failure.message, error.code);
    assert.deepEqual({ ...failure }, error);
    classified.push({ ...failure });
    return true;
  });
  // The SDK rejects a negative offset locally, before it can reach the transport.
  assert.equal(reads, error.code === 'invalid_offset' ? 0 : 1);
}

// Return SDK-produced data to Python. Only the playback engine is synthetic.
const sample = JSON.parse(readFileSync(new URL('../../../contracts/fixtures/v1/selection.json', import.meta.url), 'utf8'));
const db = new DatabaseSync(':memory:');
try {
  const outgoing = { EngineCapabilities: flags, LibraryPage: legacy };
  const playback = createPlayback({
    scope: 'example_local',
    async capabilities() { return sample.capabilities; },
    async listChoices() { return sample.page; },
    async preparePlayback(intent) { outgoing.PlaybackIntent = intent; return sample.ready; },
    async openPlayback(target) { outgoing.PlaybackTarget = target; return sample.session; },
  }, await journalFor(db));
  const preview = await playback.preview(sample.page.source_ref);
  const result = await preview.confirm(sample.page.choices[1].choice_ref, sample.intent.operation_id);
  outgoing.PlaybackSession = await result.open();
  process.stdout.write(JSON.stringify({ outgoing, classified }));
} finally {
  db.close();
}
