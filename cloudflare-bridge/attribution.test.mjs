import assert from 'node:assert/strict';
import test from 'node:test';
import { shouldRepairVerifiedOwner, marketDiscoveryProfile, deepPageBudget, skipFxOnlyUpdate } from './worker.mjs';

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


test('Skip only FX-only requests already rejected by D1',()=>{
 const old={present:1,price_eur:50000,price_byn:170000,area:48.6,rooms:1,floor:5,address:'A',title:'T',url:'U'};
 const row={...old,price_byn:171000};
 assert.equal(skipFxOnlyUpdate(old,row,['price_byn']),true);
 assert.equal(skipFxOnlyUpdate(old,row,['price_byn'],true),false);
 assert.equal(skipFxOnlyUpdate({...old,present:0},row,['price_byn']),false);
 assert.equal(skipFxOnlyUpdate({...old,_archived:true},row,['price_byn']),false);
 assert.equal(skipFxOnlyUpdate(old,{...row,url:'V'},['price_byn']),false);
 for(const k of ['price_eur','area','rooms','floor','address','title','year_built'])
   assert.equal(skipFxOnlyUpdate(old,row,['price_byn',k]),false);
 assert.equal(skipFxOnlyUpdate(old,old,[]),false);
});

test('FX request reduction preserves accepted update and event decisions',()=>{
 const base={present:1,price_eur:50000,price_byn:170000,area:48.6,rooms:1,floor:5,address:'A',title:'T',url:'U',list_time:'2026-12-01'};
 let before=0,after=0,acceptedBefore=0,acceptedAfter=0;
 for(let i=0;i<1000;i++){
  const row={...base,price_byn:171000,...(i%10===0?{price_eur:51000}:{})};
  const diffs=['price_eur','price_byn'].filter(k=>base[k]!==row[k]);
  const triggerReject=base.price_eur===row.price_eur;
  before+=1+diffs.length;
  acceptedBefore+=Number(!triggerReject)+diffs.filter(k=>k!=='price_byn').length;
  if(!skipFxOnlyUpdate(base,row,diffs)){
   after+=1+diffs.filter(k=>k!=='price_byn').length;
   acceptedAfter+=Number(!triggerReject)+diffs.filter(k=>k!=='price_byn').length;
  }
 }
 assert.equal(acceptedBefore,acceptedAfter);
 assert.equal(before,2100);
 assert.equal(after,200);
});

test('FX optimization conservatively retains requests when listing date differs',()=>{
 const old={present:1,price_byn:170000,list_time:'old'};
 assert.equal(skipFxOnlyUpdate(old,{...old,price_byn:171000,list_time:'new'},['price_byn']),false);
});

test('FX optimization is disabled by default and reversible',async()=>{
 const {fxSkipEnabled}=await import('./worker.mjs');
 for(const value of [undefined,'0','false',true,1])assert.equal(fxSkipEnabled({BIR_FX_SKIP_ENABLED:value}),false);
 assert.equal(fxSkipEnabled({BIR_FX_SKIP_ENABLED:'1'}),true);
});
