import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import * as validators from '../src/engine/validation.ts';

function* documents(folder) {
  const base = new URL('../../../contracts/' + folder + '/v1/', import.meta.url);
  for (const file of readdirSync(base).sort()) {
    if (file.endsWith('.json')) yield [file, JSON.parse(readFileSync(new URL(file, base), 'utf8'))];
  }
}

const selection = {
  capabilities: 'EngineCapabilities',
  page: 'ChoicePage',
  intent: 'PlaybackIntent',
  ready: 'PlaybackJob',
  session: 'PlaybackSession',
};

export const schemas = new Map();
export const cases = [];
for (const [, doc] of documents('schemas')) {
  assert.equal(doc.$schema, 'https://json-schema.org/draft/2020-12/schema');
  schemas.set(doc.title, doc);
  for (const [name, schema] of Object.entries(doc.$defs ?? {})) schemas.set(name, schema);
}

function add(key, group, name, value) {
  const check = validators['is' + name];
  assert.ok(schemas.has(name), 'missing schema for ' + name);
  assert.equal(typeof check, 'function', 'missing SDK guard for ' + name);
  cases.push({ key, group, name, value, check });
}

for (const [file, groups] of documents('fixtures')) {
  if (file === 'selection.json') {
    for (const [field, name] of Object.entries(selection)) {
      add(file + '/' + field, 'legacy-compat', name, groups[field]);
    }
    continue;
  }
  for (const [group, models] of Object.entries(groups)) {
    assert.ok(['valid', 'legacy-compat', 'invalid'].includes(group));
    for (const [name, rows] of Object.entries(models)) {
      assert.ok(Array.isArray(rows) && rows.length > 0);
      rows.forEach((row, index) => add([file, group, name, index].join('/'), group, name, row));
    }
  }
}
