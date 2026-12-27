// Executed by tests/contracts/test_client_api.py against real, isolated FastAPI responses.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { connectRemoteLibrary, createLibrary } from '@quark-vod/sdk';

const responses = new Map(Object.entries(JSON.parse(readFileSync(0, 'utf8'))));
const engine = await connectRemoteLibrary(async path => {
  const { status, body } = responses.get(path);
  responses.delete(path);
  return { status, async json() { return body; } };
});
const view = await createLibrary(engine).browse();
assert.equal(responses.size, 0);
assert.equal(view.more, null);
assert.deepEqual(view.items.map(row => [row.title, row.season, row.episode, row.spec.dynamic_range.value]),
  [['示例剧', 1, 3, 'hdr10+'], ['示例剧', 1, 3, 'sdr']]);
assert.equal((await engine.capabilities()).exact_choice, false);
