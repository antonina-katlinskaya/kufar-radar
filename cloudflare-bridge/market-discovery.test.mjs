import test from 'node:test';
import assert from 'node:assert/strict';
import {marketAccountPlan,marketDiscoveryProfile,marketBatches} from './worker.mjs';

test('market discovery preserves account identity without creating census profiles',()=>{
  const account='O05lpmbarZidEKQIuAn6FIg';
  const plan=marketAccountPlan(account,null,new Set());
  assert.equal(plan.accountId,account);
  assert.equal(plan.profile,marketDiscoveryProfile(account));
  assert.equal(plan.profile,'account:'+account);
  assert.equal(plan.register,false);
});

test('existing market accounts also never request a kufar_profiles insert',()=>{
  const account='O3XlAD3bRmj-FWJEyN743OY';
  const profile='account:'+account;
  assert.equal(marketAccountPlan(account,{profile_id:profile},new Set([profile])).register,false);
  assert.equal(marketAccountPlan(account,null,new Set([profile])).register,false);
});

test('market write batching persists ad/event statements without profile registration',async()=>{
  const calls=[];
  const db={async batch(statements){calls.push(statements);return statements.map(()=>({meta:{changes:1}}));}};
  const groups=[{writes:[{sql:'ad1'},{sql:'event1'}]},{writes:[{sql:'ad2'}]}];
  const discovered=await marketBatches(db,groups);
  assert.equal(discovered,0);
  assert.deepEqual(calls.flat(),groups.flatMap(g=>g.writes));
});
