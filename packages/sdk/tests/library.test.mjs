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
const cursor = 'a'.repeat(76);
const full = Array.from({ length: 50 }, (_, i) => ({ ...items[0], entry_ref: 'row_' + i }));
const firstPage = { ...page, items: full, next_offset: 50, next_cursor: cursor };
const finalPage = { ...page, offset: null, next_cursor: null };

test('versioned read-only port shows both editions; no write method or leaked backend fields', async () => {
  const paths = [];
  const engine = await connectRemoteLibrary(async path => {
    paths.push(path);
    if (path.endsWith('/capabilities')) return reply(caps);
    return reply(page);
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

test('host mutation after validation cannot add fields to a returned page', async () => {
  const response = structuredClone(page);
  const engine = await connectRemoteLibrary(async path => path.endsWith('/capabilities')
    ? reply(caps) : { status: 200, json: async () => response });
  const saved = await engine.listSaved(0);
  response.items[0].path = '/private';
  response.items[0].spec.dynamic_range.value = '/private';
  response.next_offset = 1;
  assert.deepEqual(saved, page);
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

test('offset callers keep numeric positions and more follows only the cursor on capable servers', async () => {
  const paths = [];
  const engine = await connectRemoteLibrary(async path => {
    paths.push(path);
    if (path.endsWith('/capabilities')) return reply(caps);
    if (path.endsWith('offset=0')) return reply(firstPage);
    if (path.endsWith('offset=50')) return reply({ ...page, offset: 50, next_cursor: null });
    return reply(finalPage);
  });
  assert.deepEqual(await engine.listSaved(0), firstPage);
  assert.equal((await engine.listSaved(50)).offset, 50);
  const library = createLibrary(engine);
  const first = await library.browse();
  const next = await first.more();
  assert.deepEqual(next.items, items);
  assert.equal(next.more, null);
  assert.equal(paths.at(-1), '/api/client/v1/library?cursor=' + cursor);
  const current = await library.browse();
  await assert.rejects(first.more(), /library_stale/);
  library.dispose();
  await assert.rejects(current.more(), /scope_changed/);
  assert.equal(paths.length, 6);
});

test('cursor validation is strict on input, page size, continuations and scope', async () => {
  let response = firstPage;
  let reads = 0;
  const engine = await connectRemoteLibrary(async path => {
    if (path.endsWith('/capabilities')) return reply(caps);
    reads++;
    return reply(response);
  });
  for (const bad of ['', null, 4, cursor.slice(1), cursor + '=', cursor.slice(1) + '/', cursor + '&offset=0']) {
    await assert.rejects(engine.listSavedAfter(bad), /invalid_cursor/);
  }
  for (const bad of [-1, 2 ** 31, 1.5, '0', null, cursor]) {
    await assert.rejects(engine.listSaved(bad), /invalid_offset/);
  }
  assert.equal(reads, 0);
  for (const change of [
    { next_cursor: 'bad' }, { next_cursor: null }, { next_cursor: 12 },
    { next_offset: null }, { next_offset: 49 }, { offset: null },
    { items, next_offset: items.length }, { items: [...full, items[0]], next_offset: 51 },
  ]) {
    response = { ...firstPage, ...change };
    await assert.rejects(engine.listSaved(0), /invalid_response/);
  }
  for (const invalid of [
    { ...page, offset: null }, { ...finalPage, offset: 0 }, { ...finalPage, next_offset: 2 },
    { ...finalPage, next_cursor: 'a'.repeat(77) }, { ...finalPage, items: [...full, items[0]] },
    { ...finalPage, items: full, next_cursor: cursor }, { ...finalPage, next_cursor: 'b'.repeat(76) },
    { ...finalPage, items: [items[0], items[0]] },
  ]) {
    response = invalid;
    await assert.rejects(engine.listSavedAfter(cursor), /invalid_response/);
  }
  response = { ...finalPage, scope: 'rotated' };
  await assert.rejects(engine.listSavedAfter(cursor), /scope_changed/);
});

test('an expired cursor never reads the error body, retries or falls back to offset', async () => {
  let calls = 0;
  const engine = await connectRemoteLibrary(async path => {
    if (path.endsWith('/capabilities')) return reply(caps);
    if (path.endsWith('offset=0')) return reply(firstPage);
    calls++;
    assert.equal(path, '/api/client/v1/library?cursor=' + cursor);
    return { status: 400, json: assert.fail };
  });
  const first = await createLibrary(engine).browse();
  await assert.rejects(first.more(), /invalid_cursor/);
  assert.equal(calls, 1);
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
    { remote_path: '/private' },
    { items: items.map(entry => ({ ...entry, remote_path: '/private', fid: 'private' })) },
    { items: [{ ...items[0], spec: { ...items[0].spec, path: '/private' } }] },
    { contract_version: '1' }, { items: null }, { items: [items[0], items[0]] }, { offset: 1 },
    { next_offset: 0 }, { next_offset: 3 }, { items: [], next_offset: 1 },
    ...[{ entry_ref: 'https://invalid' }, { title: '/private/path' }, { title: 'x'.repeat(257) }, { variant: 'url' },
      { size_bytes: Number.MAX_SAFE_INTEGER + 1 }, { size_bytes: 0 }, { season: true }, { episode: -1 },
      { season: 2 ** 31 }, { episode: 2 ** 31 },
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
