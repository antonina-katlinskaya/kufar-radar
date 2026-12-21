import test from 'node:test';
import assert from 'node:assert/strict';
import {marketAccountPlan,marketDiscoveryProfile,marketBatches} from './worker.mjs';

test('market discovery preserves account identity without writing a census profile',()=>{
  const account='O05lpmbarZidEKQIuAn6FIg';
  const plan=marketAccountPlan(account,null,new Set());
  assert.equal(plan.accountId,account);
  assert.equal(plan.profile,marketDiscoveryProfile(account));
  assert.equal(plan.profile,'account:'+account);
  assert.equal(plan.register,false);
});

test('existing market account identity remains stable without profile table lookup',()=>{
  const account='O3XlAD3bRmj-FWJEyN743OY';
  const plan=marketAccountPlan(account,{profile_id:'account:'+account},new Set());
  assert.equal(plan.profile,'account:'+account);
  assert.equal(plan.accountId,account);
  assert.equal(plan.register,false);
});

test('market batches retain ad/event writes and do not depend on profile insert statements',async()=>{
  const calls=[];
  const db={async batch(statements){calls.push(statements);return statements.map(()=>({meta:{changes:1}}));}};
  const groups=[{writes:[{sql:'ad1'},{sql:'event1'}]},{writes:[{sql:'ad2'}]}];
  const discovered=await marketBatches(db,groups);
  assert.equal(discovered,0);
  assert.deepEqual(calls.flat(),groups.flatMap(g=>g.writes));
});
