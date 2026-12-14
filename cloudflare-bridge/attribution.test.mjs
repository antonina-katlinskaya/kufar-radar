import assert from 'node:assert/strict';
import test from 'node:test';
import { shouldRepairVerifiedOwner, marketDiscoveryProfile, deepPageBudget } from './worker.mjs';

test('Recover market-discovered ads for every observed verified numeric profile', () => {
  for (const profile of ['11093294','11077002','11080367','8517496','11162944','10704279','9401805','12345678']) {
    assert.equal(shouldRepairVerifiedOwner('account:some-id',profile),true);
    assert.equal(shouldRepairVerifiedOwner('account:another-id',Number(profile)),true);
  }
  assert.equal(shouldRepairVerifiedOwner('account:O0l8BjjGZPNkLsn0jEEaDfE','11093294'),true);
});

test('Do not overwrite already assigned numeric profiles or trust nonnumeric observations', () => {
  assert.equal(shouldRepairVerifiedOwner('8517496','8517496'),false);
  assert.equal(shouldRepairVerifiedOwner('11093294','8517496'),false);
  assert.equal(shouldRepairVerifiedOwner(null,'11093294'),false);
  assert.equal(shouldRepairVerifiedOwner('account:some-id','account:another-id'),false);
  assert.equal(shouldRepairVerifiedOwner('account:some-id',null),false);
  assert.equal(shouldRepairVerifiedOwner('account:some-id','market'),false);
});

test('Raw market account identifiers are provisional, never numeric profile IDs', () => {
  assert.equal(marketDiscoveryProfile('11093294'),'account:11093294');
  assert.equal(marketDiscoveryProfile('O0l8BjjGZPNkLsn0jEEaDfE'),'account:O0l8BjjGZPNkLsn0jEEaDfE');
});

test('Only Alyona profile gets two additional deep pages', () => {
  assert.equal(deepPageBudget('11093294'), 4);
  assert.equal(deepPageBudget(11093294), 4);
  for (const profile of ['11077002','11080367','8517496','11162944','10704279','9401805']) {
    assert.equal(deepPageBudget(profile), 2);
  }
});

import { shouldRegisterMarketAccount as monolithic } from './worker.mjs';
import { shouldRegisterMarketAccount as split } from '../rehearsal/stage24/bridge.mjs';
for (const [label, register] of [['monolithic',monolithic],['split',split]]) {
  test(label+' discovers new sellers without accumulating aliases of existing ads',()=>{
    const known=new Map([['known','account:known'],['verified','12345678']]);
    assert.equal(register('new',undefined,known),true);
    assert.equal(register('new',{profile_id:'account:new'},known),true);
    assert.equal(register('new',{profile_id:'account:old'},known),false);
    assert.equal(register('new',{profile_id:'12345678'},known),false);
    assert.equal(register('known',undefined,known),false);
    assert.equal(register('verified',undefined,known),false);
    assert.equal(register(123,undefined,new Map([['123','account:123']])),false);
    assert.equal(register(null,undefined,known),false);
    assert.equal(register('',undefined,known),false);
  });
}
