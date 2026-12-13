import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {mkdtempSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {scan,batches,propose} from './bridge.mjs';

const root=mkdtempSync(join(tmpdir(),'stage24-'));
const realDate=Date, realTimeout=globalThis.setTimeout;
let clock=Date.UTC(2026,11,12,8), profileFeed=[], marketFeed=[];
globalThis.Date=class extends realDate {constructor(...a){super(...(a.length?a:[clock]));}static now(){return clock;}};
globalThis.setTimeout=(fn,_ms,...args)=>realTimeout(fn,0,...args);
globalThis.fetch=async input=>{
 const u=new URL(String(input));
 assert.equal(u.hostname,'cre-api.kufar.by');
 assert.equal(u.pathname,'/ads-search/v1/engine/v2/search/rendered-paginated');
 const ads=u.searchParams.has('atid')?profileFeed:marketFeed;
 return {ok:true,json:async()=>({ads,total:ads.length,pagination:{pages:[]}})};
};
const ddl={
 ads:'CREATE TABLE kufar_ads_live(ad_id TEXT PRIMARY KEY,profile_id TEXT,observed_at TEXT,list_time TEXT,price_eur REAL,price_byn REAL,area REAL,rooms INTEGER,floor INTEGER,address TEXT,title TEXT,url TEXT,raw_json TEXT,first_seen TEXT,last_seen TEXT,present INTEGER); CREATE TABLE kufar_bridge_events(event_id INTEGER PRIMARY KEY AUTOINCREMENT,ad_id TEXT,observed_at TEXT,event_type TEXT,field TEXT,old_value TEXT,new_value TEXT,scan_id TEXT);',
 bir:'CREATE TABLE bir_objects(id TEXT PRIMARY KEY,house TEXT,listing_json TEXT,detail_json TEXT,first_seen TEXT,last_seen TEXT,present INTEGER,missing_checks INTEGER,detail_fetched_at TEXT);',
 bridge:'CREATE TABLE kufar_profiles(profile_id TEXT PRIMARY KEY,account_id TEXT,company TEXT,contact_names TEXT,profile_url TEXT,source TEXT,enabled INTEGER,first_seen TEXT,last_seen TEXT); CREATE TABLE kufar_bridge_state(profile_id TEXT PRIMARY KEY,cursor TEXT,page_number INTEGER,last_cycle_at TEXT,last_success_at TEXT); CREATE TABLE kufar_import_scans(scan_id TEXT PRIMARY KEY,observed_at TEXT,profile_id TEXT,api_total INTEGER,seen_total INTEGER,mw_total INTEGER,status TEXT,error TEXT); CREATE TABLE kufar_match_proposals(ad_id TEXT PRIMARY KEY,proposed_bir_id TEXT,level TEXT,candidate_count INTEGER,address_count INTEGER,area REAL,rooms INTEGER,floor INTEGER,address TEXT,computed_at TEXT);'
};
const dbs={};
const metrics={};
let fault=null;
function open(name,init=false){
 const sql=new DatabaseSync(join(root,name+'.sqlite'));
 if(init)sql.exec(ddl[name]);
 const stats=metrics[name]??={queries:0,returned:0,changes:0,batches:[],rollbacks:0};
 function exec(stmt,mode){
  assert.equal(stmt.owner,name,'wrong database binding');
  if(fault?.(name,stmt.sql,'before'))throw Error('injected '+name+' statement');
  const prepared=sql.prepare(stmt.sql);
  stats.queries++;
  if(mode==='all'){const results=prepared.all(...stmt.params);stats.returned+=results.length;return {results};}
  const out=prepared.run(...stmt.params);
  stats.changes+=Number(out.changes);
  if(fault?.(name,stmt.sql,'after'))throw Error('injected '+name+' after statement');
  return out;
 }
 const adapter={prepare(query){
  const make=(...params)=>{const stmt={owner:name,sql:query,params};return {stmt,all:async()=>exec(stmt,'all'),first:async()=>exec(stmt,'all').results[0]??null,run:async()=>exec(stmt,'run')};};
  return {...make(),bind:make};
 },async batch(items){
  assert.ok(items.length>0&&items.length<=35);
  stats.batches.push(items.length);
  sql.exec('BEGIN IMMEDIATE');
  try{const results=items.map(x=>exec(x.stmt,'run'));sql.exec('COMMIT');return results;}
  catch(e){sql.exec('ROLLBACK');stats.rollbacks++;throw e;}
 }};
 return {sql,adapter};
}
function restart(){for(const n of Object.keys(dbs)){dbs[n].sql.close();dbs[n]=open(n);}}
function env(){return {ADS_DB:dbs.ads.adapter,BIR_DB:dbs.bir.adapter,BRIDGE_DB:dbs.bridge.adapter};}
function rows(n,q,...params){return dbs[n].sql.prepare(q).all(...params);}
function count(n,t){return rows(n,'SELECT COUNT(*) AS n FROM '+t)[0].n;}
function eventCounts(prefix){return Object.fromEntries(rows('ads',"SELECT event_type||COALESCE(':'||field,'') AS kind,COUNT(*) AS n FROM kufar_bridge_events WHERE ad_id LIKE ? GROUP BY kind",prefix+'%').map(r=>[r.kind,r.n]));}
function ads(prefix,price=100,address='Николы Теслы ул, 33, Минск'){
 return Array.from({length:20},(_,i)=>({ad_id:prefix+i,account_id:prefix==='p'?1:2,company_ad:true,subject:'Минск Мир',ad_parameters:[{p:'size',v:40},{p:'rooms',v:1},{p:'floor',v:2}],account_parameters:[{p:'address',v:address}],calculator:[{currency:'EUR',price:price*100}],list_time:'2026-12-01T10:00:00Z'}));
}
async function tick(){clock+=61*60000;return scan(env());}
function proposals(prefix,id){const r=rows('bridge','SELECT proposed_bir_id,level FROM kufar_match_proposals WHERE ad_id LIKE ?',prefix+'%');assert.equal(r.length,20);assert.ok(r.every(x=>x.proposed_bir_id===id&&x.level==='ADDRESS_UNIQUE'));}
try{
 for(const n of ['ads','bir','bridge'])dbs[n]=open(n,true);
 dbs.bridge.sql.exec("INSERT INTO kufar_profiles(profile_id,account_id,source,enabled) VALUES('11093294','1','v7_census',1),('account:2','2','market_discovery',1)");
 for(const [id,house] of [['b1','Дом 4.2'],['b2','Дом 11.1']])dbs.bir.sql.prepare("INSERT INTO bir_objects(id,house,detail_json,present) VALUES(?,?,?,1)").run(id,house,JSON.stringify({comnat:1,etaj:2,obschPloschad:40}));
 // Actual existing write guard: computed_at alone must not cause a write.
 dbs.bridge.sql.exec("CREATE TRIGGER opt_kufar_skip_unchanged_proposal_update BEFORE UPDATE ON kufar_match_proposals WHEN OLD.proposed_bir_id IS NEW.proposed_bir_id AND OLD.level IS NEW.level AND OLD.candidate_count IS NEW.candidate_count AND OLD.address_count IS NEW.address_count AND OLD.area IS NEW.area AND OLD.rooms IS NEW.rooms AND OLD.floor IS NEW.floor AND OLD.address IS NEW.address BEGIN SELECT RAISE(IGNORE); END;");
 let calls=0;
 await assert.rejects(()=>batches({batch:async()=>{calls++;}},[Array(35).fill(1),[1],Array(36).fill(1)]),/oversize/);
 assert.equal(calls,0);
 profileFeed=ads('p');marketFeed=ads('m');
 // Fail in the second source transaction after the object INSERT, before its history.
 let inserted=0;
 fault=(n,q,when)=>n==='ads'&&when==='before'&&q.startsWith('INSERT INTO kufar_bridge_events')&&++inserted===12;
 let r=await tick();assert.equal(r.ok,false);
 assert.equal(count('ads','kufar_ads_live'),31);assert.equal(count('ads','kufar_bridge_events'),31);
 restart();fault=(n,q,when)=>n==='bir'&&when==='before'&&q.includes('FROM bir_objects');
 r=await tick();assert.equal(r.failures.length,0);assert.equal(r.proposalRecovery.ok,false);
 assert.equal(count('ads','kufar_ads_live'),40);assert.equal(count('ads','kufar_bridge_events'),40);assert.equal(count('ads','pending_proposals'),9);
 // Fail after target transaction commits but before the versioned source acknowledgement.
 restart();let once=true;
 fault=(n,q,when)=>n==='ads'&&when==='before'&&q.startsWith('DELETE FROM pending_proposals')&&once&&(once=false,true);
 r=await tick();assert.equal(r.proposalRecovery.ok,false);assert.equal(count('ads','pending_proposals'),9);
 restart();fault=null;r=await tick();assert.equal(r.ok,true);assert.equal(count('ads','pending_proposals'),0);
 proposals('p','b1');proposals('m','b1');
 // Both paths: prices, addresses, an outage of Bir, then a later change supersedes pending.
 profileFeed=ads('p',110);marketFeed=ads('m',110);r=await tick();assert.equal(r.ok,true);
 profileFeed=ads('p',110,'Игоря Лученка ул, 18, Минск');marketFeed=ads('m',110,'Игоря Лученка ул, 18, Минск');
 fault=(n,q,when)=>n==='bir'&&when==='before'&&q.includes('FROM bir_objects');
 r=await tick();assert.equal(r.failures.length,0);assert.equal(r.proposalRecovery.ok,false);assert.equal(count('ads','pending_proposals'),40);
 // Revert p to original address before the first matching request is replayed.
 profileFeed=ads('p',110);restart();fault=null;r=await tick();assert.equal(r.ok,true);
 proposals('p','b1');proposals('m','b2');assert.equal(count('ads','pending_proposals'),0);
 // A delayed older proposal must not override a newer identical result even with the no-op trigger.
 const p=rows('bridge',"SELECT version FROM proposal_applied_versions WHERE ad_id='p0'")[0].version;
 await propose(env().BIR_DB,env().BRIDGE_DB,{id:'p0',area:40,rooms:1,floor:2,address:'Игоря Лученка ул, 18, Минск',raw_json:'{}'},new realDate(realDate.parse(p)-1).toISOString());
 proposals('p','b1');
 // Profile disappearance requires two complete checks; failed checkpoint rolls back both rows.
 profileFeed=[];
 let before=rows('bridge',"SELECT * FROM kufar_bridge_state WHERE profile_id='11093294'")[0];
 once=true;fault=(n,q,when)=>n==='bridge'&&when==='before'&&q.startsWith('INSERT INTO kufar_bridge_seen_state')&&once&&(once=false,true);
 r=await tick();assert.equal(r.ok,false);
 assert.deepEqual(rows('bridge',"SELECT * FROM kufar_bridge_state WHERE profile_id='11093294'")[0],before);
 assert.equal(rows('ads',"SELECT COUNT(*) n FROM kufar_ads_live WHERE ad_id LIKE 'p%' AND present=1")[0].n,20);
 fault=null;r=await tick();assert.equal(r.ok,true);r=await tick();assert.equal(r.ok,true);
 assert.equal(rows('ads',"SELECT COUNT(*) n FROM kufar_ads_live WHERE ad_id LIKE 'p%' AND present=0")[0].n,20);
 profileFeed=ads('p',110);r=await tick();assert.equal(r.ok,true);r=await tick();assert.equal(r.ok,true);
 assert.deepEqual(eventCounts('p'),{appeared:20,'field_changed:price_eur':20,'field_changed:address':40,disappeared:20,returned:20});
 assert.deepEqual(eventCounts('m'),{appeared:20,'field_changed:price_eur':20,'field_changed:address':20});
 assert.equal(count('ads','kufar_bridge_events'),180);
 assert.equal(count('ads','pending_proposals'),0);
 for(const n of Object.keys(dbs))assert.equal(rows(n,'PRAGMA integrity_check')[0].integrity_check,'ok');
 console.log(JSON.stringify({stage24_full_bridge:true,production_writes:0,network_requests:0,profile_events:eventCounts('p'),market_events:eventCounts('m'),metrics,limitations:'SQLite row changes and returned rows, not D1 billed usage; market does not infer disappearance from partial feed'}));
}finally{for(const d of Object.values(dbs))d.sql.close();rmSync(root,{recursive:true,force:true});globalThis.Date=realDate;globalThis.setTimeout=realTimeout;}
