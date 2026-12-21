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

