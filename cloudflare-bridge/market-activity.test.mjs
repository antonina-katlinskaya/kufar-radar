import assert from 'node:assert/strict';
import test from 'node:test';
import {marketPositiveObservation,scanMarket} from './worker.mjs';

test('positive evidence is scoped to exact ad ID and provisional ownership',()=>{
 const now='2026-12-31T12:00:00Z',base={ad_id:'1',profile_id:'account:a',present:1,last_seen:'2026-12-20T12:00:00Z'};
 assert.deepEqual(marketPositiveObservation(base,'1',now),{returned:false,refresh:true});
 for(const other of [{...base,profile_id:'11077002'}, {...base,ad_id:'2'}, {...base,_archived:true}, {...base,last_seen:'2026-12-27T00:00:00Z'}])
  assert.deepEqual(marketPositiveObservation(other,'1',now),{returned:false,refresh:false});
 assert.deepEqual(marketPositiveObservation({...base,present:0},'1',now),{returned:true,refresh:false});
 assert.deepEqual(marketPositiveObservation({...base,present:0,profile_id:'11077002'},'1',now),{returned:false,refresh:false});
 assert.deepEqual(marketPositiveObservation(null,'1',now),{returned:false,refresh:false});
 assert.deepEqual(marketPositiveObservation(base,'1','invalid'),{returned:false,refresh:false});
});

test('market scan refreshes stale hits and restores returned rows without deactivating missing ads',async()=>{
 const now=new Date().toISOString();
 const ads=[1,2,3,4,5].map(i=>({ad_id:i,account_id:'a',company_ad:true,subject:'Минск Мир',ad_parameters:[],account_parameters:[]}));
 const base=(ad,fields={})=>({ad_id:String(ad.ad_id),profile_id:'account:a',present:1,last_seen:'2026-01-01T00:00:00Z',observed_at:'2026-01-01T00:00:00Z',first_seen:'2026-01-01T00:00:00Z',price_eur:null,price_byn:null,area:null,rooms:null,floor:null,address:null,title:ad.subject,url:'https://re.kufar.by/vi/'+ad.ad_id,list_time:null,raw_json:JSON.stringify(ad),...fields});
 const old=[base(ads[0]),base(ads[1],{last_seen:now}),base(ads[2],{present:0}),base(ads[3],{present:0,profile_id:'11077002'}),base(ads[4],{present:0,_archived:true})];
 const executed=[];
 const db={prepare(sql){const q={sql,params:[],bind(...params){return {...q,params}},async first(){return null},async all(){if(sql.includes('SELECT rowid AS rowid'))return {results:old};throw Error('unexpected query '+sql)},async run(){executed.push(this);return {results:[]}}};return q},async batch(items){executed.push(...items);return items.map(()=>({results:[]}))}};
 const original=globalThis.fetch;
 globalThis.fetch=async()=>({ok:true,json:async()=>({ads,total:ads.length,pagination:{pages:[]}})});
 try{
  const result=await scanMarket({BIR_DB:db,BIR_FX_SKIP_ENABLED:'1'});
  assert.equal(result.added,0);assert.equal(result.changed,2);
  const fresh=executed.filter(x=>x.sql.includes('SET last_seen=? WHERE'));
  assert.equal(fresh.length,1);assert.equal(fresh[0].params[1],'1');
  const update=executed.filter(x=>x.sql.includes('SET observed_at=?,last_seen=?'));
  assert.equal(update.length,1);assert.equal(update[0].params.at(-1),'3');
  const inserts=executed.filter(x=>x.sql.startsWith('INSERT INTO kufar_ads_live'));
  assert.equal(inserts.length,1);assert.equal(inserts[0].params[0],'5');
  assert.equal(inserts[0].params.at(-1),1);
  const event=executed.filter(x=>x.sql.startsWith('INSERT INTO kufar_bridge_events'));
  assert.deepEqual(event.map(x=>[x.params[0],x.params[2]]),[['3','returned'],['5','returned']]);
  assert.ok(!executed.some(x=>/SET present=0|DELETE FROM kufar_ads_live/.test(x.sql)));
 }finally{globalThis.fetch=original}
});
