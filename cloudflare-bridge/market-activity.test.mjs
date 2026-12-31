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

import {DatabaseSync} from 'node:sqlite';
test('production table and FX trigger: guarded refresh changes only last_seen',()=>{
 const db=new DatabaseSync(':memory:');
 db.exec("CREATE TABLE kufar_ads_live(ad_id TEXT PRIMARY KEY,profile_id TEXT NOT NULL,observed_at TEXT NOT NULL,list_time TEXT,price_eur REAL,price_byn REAL,area REAL,rooms INTEGER,floor INTEGER,address TEXT,title TEXT,url TEXT,raw_json TEXT NOT NULL,first_seen TEXT NOT NULL,last_seen TEXT NOT NULL,present INTEGER NOT NULL DEFAULT 1);\nCREATE TABLE kufar_bridge_events(event_id INTEGER PRIMARY KEY AUTOINCREMENT,ad_id TEXT NOT NULL,observed_at TEXT NOT NULL,event_type TEXT NOT NULL,field TEXT,old_value TEXT,new_value TEXT,scan_id TEXT NOT NULL);\nCREATE TRIGGER opt_kufar_skip_fx_only_update\nBEFORE UPDATE ON kufar_ads_live\nWHEN OLD.present IS NEW.present\n AND OLD.price_eur IS NEW.price_eur\n AND OLD.area IS NEW.area\n AND OLD.rooms IS NEW.rooms\n AND OLD.floor IS NEW.floor\n AND OLD.address IS NEW.address\n AND OLD.title IS NEW.title\n AND OLD.url IS NEW.url\n AND OLD.profile_id IS NEW.profile_id\n AND OLD.list_time IS NEW.list_time\n AND OLD.price_byn IS NOT NEW.price_byn\nBEGIN\n  SELECT RAISE(IGNORE);\nEND;\nCREATE TRIGGER opt_kufar_skip_price_byn_event\nBEFORE INSERT ON kufar_bridge_events\nWHEN NEW.event_type='field_changed' AND NEW.field='price_byn'\nBEGIN\n  SELECT RAISE(IGNORE);\nEND;");
 db.exec("INSERT INTO kufar_ads_live(ad_id,profile_id,observed_at,raw_json,first_seen,last_seen,present,price_eur,price_byn) VALUES('1','account:a','2026-10-01','{}','2026-10-01','2026-10-01',1,100,300)");
 const prior=db.prepare("SELECT * FROM kufar_ads_live WHERE ad_id='1'").get();
 const q=db.prepare("UPDATE kufar_ads_live SET last_seen=? WHERE ad_id=? AND profile_id=? AND present=1 AND last_seen IS ?");
 assert.equal(q.run('2026-12-31','1','account:a','2026-10-01').changes,1);
 assert.deepEqual({...db.prepare("SELECT * FROM kufar_ads_live WHERE ad_id='1'").get()},{...prior,last_seen:'2026-12-31'});
 assert.equal(q.run('2027-01-01','1','account:a','2026-10-01').changes,0);
 db.exec("UPDATE kufar_ads_live SET present=0 WHERE ad_id='1'");
 assert.equal(q.run('2027-01-01','1','account:a','2026-12-31').changes,0);
 db.exec("UPDATE kufar_ads_live SET present=1,price_byn=310 WHERE ad_id='1'");
 assert.equal(db.prepare("SELECT present FROM kufar_ads_live WHERE ad_id='1'").get().present,1);
 assert.equal(db.prepare("SELECT price_byn FROM kufar_ads_live WHERE ad_id='1'").get().price_byn,310);
 assert.equal(db.prepare("SELECT count(*) AS n FROM kufar_bridge_events").get().n,0);
 db.close();
});
