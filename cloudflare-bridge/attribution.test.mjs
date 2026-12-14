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

import {DatabaseSync} from 'node:sqlite';
import {marketAccountPlan,linkedMarketProfile,marketBatches} from './worker.mjs';

test('Market aliases are only registered for new cards or repair of their exact stored provisional owner',()=>{
 const known=new Set(['account:known']);
 assert.deepEqual(marketAccountPlan(123,null,known),{accountId:'123',profile:'account:123',register:true});
 assert.equal(marketAccountPlan('123',{profile_id:'8517496'},known).register,false);
 assert.equal(marketAccountPlan('123',{profile_id:'account:older'},known).register,false);
 assert.equal(marketAccountPlan('123',{profile_id:'account:123'},known).register,true);
 assert.equal(marketAccountPlan('known',null,known).register,false);
 assert.deepEqual(marketAccountPlan(null,null,known),{accountId:null,profile:'account:',register:true});
 assert.equal(marketAccountPlan(undefined,{profile_id:'account:existing'},known).register,false);
});

function fixture(){
 const sql=new DatabaseSync(':memory:');
 sql.exec(`CREATE TABLE kufar_ads_live(ad_id TEXT PRIMARY KEY,profile_id TEXT NOT NULL);
 CREATE TABLE kufar_profiles(profile_id TEXT PRIMARY KEY,account_id TEXT UNIQUE,company TEXT,contact_names TEXT,source TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,first_seen TEXT NOT NULL,last_seen TEXT);
 CREATE TABLE events(ad_id TEXT PRIMARY KEY);
 INSERT INTO kufar_profiles VALUES('8517496','shared',NULL,NULL,'v7_census',1,'now','now');
 INSERT INTO kufar_ads_live VALUES('known-ad','8517496'),('other-ad','account:older'),('repair-ad','account:repair');`);
 const sizes=[];
 const db={prepare(query){return {bind(...args){return {query,args}}}},async batch(items){
  sizes.push(items.length);sql.exec('BEGIN');try{const r=items.map(x=>({meta:sql.prepare(x.query).run(...x.args)}));sql.exec('COMMIT');return r;}catch(e){sql.exec('ROLLBACK');throw e;}
 }};
 return {sql,db,sizes};
}
test('Real SQLite conditional inserts cannot create a profile without its matching card',async()=>{
 const {sql,db}=fixture();
 try {
  const make=(id,account)=>linkedMarketProfile(db,marketAccountPlan(account,null,new Set()),id,'Company','Seller','now');
  const groups=[{writes:[make('known-ad','new-alias')],profileStatement:true},
   {writes:[make('other-ad','new-alias')],profileStatement:true},
   {writes:[make('missing-ad','new-alias')],profileStatement:true},
   {writes:[make('repair-ad','repair')],profileStatement:true}];
  assert.equal(await marketBatches(db,groups),1);
  assert.deepEqual(sql.prepare("SELECT profile_id FROM kufar_profiles WHERE source='market_discovery'").all().map(x=>x.profile_id),['account:repair']);
  const p=marketAccountPlan('shared',null,new Set());
  const newAd=db.prepare('INSERT INTO kufar_ads_live VALUES(?,?)').bind('new',p.profile);
  const event=db.prepare('INSERT INTO events VALUES(?)').bind('new');
  assert.equal(await marketBatches(db,[{writes:[newAd,event,make('new','shared')],profileStatement:true}]),1);
  assert.equal(sql.prepare("SELECT account_id FROM kufar_profiles WHERE profile_id='account:shared'").get().account_id,null);
  assert.equal(sql.prepare("SELECT account_id FROM kufar_profiles WHERE profile_id='8517496'").get().account_id,'shared');
  assert.equal(sql.prepare("SELECT COUNT(*) AS n FROM kufar_profiles p WHERE p.source='market_discovery' AND NOT EXISTS(SELECT 1 FROM kufar_ads_live a WHERE a.profile_id=p.profile_id)").get().n,0);
 }finally{sql.close();}
});
test('Market batch boundaries preserve whole groups and rollback a failed new card',async()=>{
 const {sql,db,sizes}=fixture();
 try{
  const groups=Array.from({length:24},(_,i)=>{const id='new'+i,account='seller'+i,p=marketAccountPlan(account,null,new Set());
   return {writes:[db.prepare('INSERT INTO kufar_ads_live VALUES(?,?)').bind(id,p.profile),db.prepare('INSERT INTO events VALUES(?)').bind(id),linkedMarketProfile(db,p,id,null,null,'now')],profileStatement:true};});
  assert.equal(await marketBatches(db,groups),24);
  assert.deepEqual(sizes,[33,33,6]);
  const id='bad',p=marketAccountPlan('failed',null,new Set());
  await assert.rejects(marketBatches(db,[{writes:[db.prepare('INSERT INTO kufar_ads_live VALUES(?,?)').bind(id,p.profile),db.prepare('INSERT INTO events VALUES(?)').bind('new0'),linkedMarketProfile(db,p,id,null,null,'now')],profileStatement:true}]));
  assert.equal(sql.prepare("SELECT COUNT(*) AS n FROM kufar_ads_live WHERE ad_id='bad'").get().n,0);
  assert.equal(sql.prepare("SELECT COUNT(*) AS n FROM kufar_profiles WHERE profile_id='account:failed'").get().n,0);
 }finally{sql.close();}
});
