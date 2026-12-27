import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { connectRemoteLibrary, createLibrary } from '@quark-vod/sdk';

const sample = JSON.parse(readFileSync(new URL('../../../contracts/fixtures/v1/selection.json', import.meta.url), 'utf8'));
const scope = 'remote_test';
const caps = { contract_version: 1, scope, browse_saved: true, exact_choice: false };
const items = sample.page.choices.map(({ spec, size_bytes }, index) => ({
  entry_ref: 'saved_' + index, category: '剧集', title: '示例剧', season: 1, episode: 3,
  variant: index ? 'sdr' : 'hdr', size_bytes, spec,
}));
const page = { contract_version: 1, scope, offset: 0, next_offset: null, items };
const reply = body => ({ status: 200, async json() { return structuredClone(body); } });

test('versioned read-only port shows both editions; no write method or leaked backend fields', async () => {
  const paths = [];
  const engine = await connectRemoteLibrary(async path => {
    paths.push(path);
    if (path.endsWith('/capabilities')) return reply(caps);
    return reply({
      ...page, items: items.map(entry => ({ ...entry, remote_path: '/private', fid: 'private' })),
    });
  });
  const result = await createLibrary(engine).browse();
  assert.deepEqual(paths, ['/api/client/v1/capabilities', '/api/client/v1/library?offset=0']);
  assert.deepEqual(result.items, items);
  assert.equal(result.more, null);
  assert.equal(engine.preparePlayback, undefined);
  assert.equal(engine.openPlayback, undefined);
  assert.equal((await engine.capabilities()).exact_choice, false);
});

test('newer capabilities cannot enable operations an adapter does not implement', async () => {
  const engine = await connectRemoteLibrary(async () => reply({ ...caps, exact_choice: true }));
  assert.equal((await engine.capabilities()).exact_choice, false);
  for (const change of [{ contract_version: 2 }, { browse_saved: false }, { browse_saved: 'yes' }]) {
    await assert.rejects(connectRemoteLibrary(async () => reply({ ...caps, ...change })), /library_unavailable/);
  }
  await assert.rejects(connectRemoteLibrary(async () => reply({ ...caps, exact_choice: 'false' })), /invalid_response/);
});

test('continuation is bound to the current view; refresh and disposal invalidate old actions', async () => {
  const engine = await connectRemoteLibrary(async path => {
    if (path.endsWith('/capabilities')) return reply(caps);
    if (path.endsWith('offset=0')) return reply({ ...page, items: [items[0]], next_offset: 1 });
    assert.equal(path, '/api/client/v1/library?offset=1');
    return reply({ ...page, items: [items[1]], offset: 1 });
  });
  const library = createLibrary(engine);
  const first = await library.browse();
  assert.deepEqual((await first.more()).items, [items[1]]);
  const current = await library.browse();
  await assert.rejects(first.more(), /library_stale/);
  library.dispose();
  await assert.rejects(current.more(), /scope_changed/);
  await assert.rejects(library.browse(), /scope_changed/);
});

test('late pages and pages for a rotated device grant are discarded', async () => {
  const delayed = Promise.withResolvers();
  const started = Promise.withResolvers();
  let calls = 0;
  const engine = await connectRemoteLibrary(async path => {
    if (path.endsWith('/capabilities')) return reply(caps);
    if (++calls === 1) { started.resolve(); return delayed.promise; }
    return reply({ ...page, scope: 'another_device' });
  });
  const library = createLibrary(engine);
  const first = library.browse();
  await started.promise;
  await assert.rejects(library.browse(), /scope_changed/);
  delayed.resolve(reply(page));
  await assert.rejects(first, /library_stale/);
});

test('reject malformed untrusted metadata, duplicates, page loops and mixed revisions', async () => {
  for (const change of [
    { contract_version: '1' }, { items: null }, { items: [items[0], items[0]] }, { offset: 1 },
    { next_offset: 0 }, { next_offset: 3 }, { items: [], next_offset: 1 },
    ...[{ entry_ref: 'https://invalid' }, { title: '/private/path' }, { variant: 'url' },
      { size_bytes: Number.MAX_SAFE_INTEGER + 1 }, { season: true }, { episode: -1 },
      { spec: { ...items[0].spec, resolution: { value: '4K', evidence: 'assumed' } } },
    ].map(fields => ({ items: [{ ...items[0], ...fields }] })),
  ]) {
    const engine = await connectRemoteLibrary(async path =>
      reply(path.endsWith('/capabilities') ? caps : { ...page, ...change }));
    await assert.rejects(createLibrary(engine).browse(), /invalid_response/);
  }
});

test('no admin fallback, redirects, error body disclosure or automatic retries', async () => {
  for (const [status, code] of [[401, 'device_unauthorized'], [403, 'device_unauthorized'],
    [404, 'client_api_unavailable'], [302, 'server_unavailable'], [503, 'server_unavailable']]) {
    let calls = 0;
    await assert.rejects(connectRemoteLibrary(async () => {
      calls++;
      return { status, json() { assert.fail('unexpected body read'); } };
    }), { message: code });
    assert.equal(calls, 1);
  }
  await assert.rejects(connectRemoteLibrary(async () => { throw new Error('private'); }),
    { message: 'server_unavailable' });
  await assert.rejects(connectRemoteLibrary(async () => ({
    status: 200, async json() { throw new Error('private'); },
  })), { message: 'invalid_response' });
});
