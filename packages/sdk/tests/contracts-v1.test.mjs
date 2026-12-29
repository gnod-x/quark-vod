import assert from 'node:assert/strict';
import { test } from 'node:test';
import { connectRemoteLibrary, contractError } from '@quark-vod/sdk';
import { isChoicePage, isLibraryPage, isSavedEntry } from '../src/engine/validation.ts';
import { cases, schemas } from './contract-cases.mjs';

const example = name => cases.find(row => row.name === name && row.group === 'valid').value;

for (const group of ['valid', 'legacy-compat', 'invalid']) {
  const rows = cases.filter(row => row.group === group);
  test('shared v1 ' + group + ' fixtures (' + rows.length + ')', () => {
    assert.ok(rows.length > 0);
    for (const { key, value, check } of rows) {
      assert.equal(check(value), group !== 'invalid', key);
    }
  });
}

test('SDK guards enforce the required and closed fields declared in every wire schema', () => {
  const covered = new Set();
  for (const { key, name, group, value, check } of cases) {
    if (group === 'invalid') continue;
    covered.add(name);
    const model = name === 'LibraryPage' ? (value.offset === null ? 'CursorSavedPage' : 'SavedPage') : name;
    const schema = schemas.get(model);
    assert.equal(schema.additionalProperties, false, key);
    assert.equal(check({ ...value, unexpected: 'private' }), false, key);
    for (const field of Object.keys(value)) assert.ok(Object.hasOwn(schema.properties, field), key);
    for (const field of schema.required) {
      assert.ok(Object.hasOwn(value, field), key);
      const copy = { ...value };
      delete copy[field];
      assert.equal(check(copy), false, key + ' missing ' + field);
    }
  }
  for (const [name, schema] of schemas) {
    if (schema.$schema) assert.ok(covered.has(name), 'missing fixture for ' + name);
  }
  assert.deepEqual(covered, new Set(cases.filter(row => row.group === 'invalid').map(row => row.name)));
});

test('all schema error codes classify deterministically and expose no upstream data', () => {
  const expected = schemas.get('ContractError').oneOf.flatMap(({ properties }) =>
    properties.code.enum.map(code => ({
      code, recovery_action: properties.recovery_action.const, retryable: properties.retryable.const,
    })));
  assert.deepEqual(expected.map(({ code }) => contractError(code)), expected);
  assert.deepEqual(new Set(expected.map(row => row.code)), new Set(cases
    .filter(row => row.name === 'ContractError' && row.group === 'valid').map(row => row.value.code)));
  assert.deepEqual(contractError('private/path'), contractError('invalid_response'));
});

test('scalar bounds and enums follow the shared definitions, including Unicode code points', () => {
  const entry = example('SavedEntry');
  const { maxLength } = schemas.get('Label');
  const { maximum } = schemas.get('SizeBytes');
  for (const [title, valid] of [
    ['🎬'.repeat(maxLength), true], ['🎬'.repeat(maxLength + 1), false], [' '.repeat(maxLength), false],
    [' a ', true], ['x\n', false], ['\ufeff \u3000', false], ['x\u009fy', false],
  ]) {
    assert.equal(isSavedEntry({ ...entry, title }), valid);
  }
  assert.equal(isSavedEntry({ ...entry, size_bytes: maximum }), true);
  assert.equal(isSavedEntry({ ...entry, size_bytes: maximum + 1 }), false);
  for (const variant of schemas.get('Variant').enum) assert.ok(isSavedEntry({ ...entry, variant }));
  for (const evidence of schemas.get('Evidence').enum) {
    const spec = { ...entry.spec, video_codec: { value: 'hevc', evidence } };
    assert.ok(isSavedEntry({ ...entry, spec }));
  }
});

test('SDK checks offset arithmetic and uniqueness of projected references', () => {
  const page = example('LibraryPage');
  const [row] = page.items;
  const { next_cursor, ...legacy } = page;
  assert.equal(isLibraryPage({ ...legacy, next_offset: 2 }), false);
  assert.equal(isLibraryPage({ ...page, items: [row, { ...row, episode: 4 }] }), false);
  const choice = example('Choice');
  assert.equal(isChoicePage({ ...example('ChoicePage'), choices: [choice, { ...choice, size_bytes: 7 }] }), false);
});

test('remote library rejects the same invalid wire values before exposing a row', async () => {
  const caps = example('DeviceCapabilities');
  const reply = value => ({ status: 200, json: async () => value });
  for (const { name, value, group, key } of cases) {
    if (group !== 'invalid') continue;
    if (name === 'DeviceCapabilities') {
      await assert.rejects(connectRemoteLibrary(async () => reply(value)), /invalid_response|library_unavailable/, key);
    }
    if (name === 'LibraryPage' || name === 'SavedEntry') {
      const page = name === 'LibraryPage' ? value : { ...example('LibraryPage'), items: [value] };
      const engine = await connectRemoteLibrary(async path => reply(path.endsWith('capabilities') ? caps : page));
      const result = page.offset === null ? engine.listSavedAfter('x'.repeat(76)) : engine.listSaved(0);
      await assert.rejects(result, /invalid_response/, key);
    }
  }
});
