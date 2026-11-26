import test from 'node:test';
import assert from 'node:assert/strict';
import {routeTab,groupFor,cleanText,terminal,runIdFromHash} from '../src/model.js';
test('old links and new groups retain fixed routes',()=>{for(const [hash,tab] of [['#automation','automation'],['#tasks/abc_123','automation'],['#settings','configuration'],['#storage','overview'],['#enhance','enhance'],['#unknown','cinema']])assert.equal(routeTab(hash),tab);assert.equal(groupFor('transfers'),'tasks');assert.equal(groupFor('lifecycle'),'storage');});
test('task deep links contain only bounded opaque IDs',()=>{assert.equal(runIdFromHash('#tasks/run-123'),'run-123');for(const hash of ['#tasks/../file','#tasks/id?token=secret','#tasks/'+('x'.repeat(101))])assert.equal(runIdFromHash(hash),'');});
test('unconfirmed results never look like success',()=>{assert.equal(terminal('unknown'),true);assert.equal(terminal('running'),false);assert.equal(terminal('partial'),true);});
test('reports redact upstream URLs and credential markers',()=>{assert.equal(cleanText('https://private.test/path?sign=secret Bearer hidden __puus=private'),'[地址已隐藏] [凭据已隐藏] [凭据已隐藏]');});
