import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {mkdtempSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {scan,refreshAllDetails,batches} from './bir.mjs';
const root=mkdtempSync(join(tmpdir(),'stage24-bir-'));
const RealDate=Date;let clock=Date.UTC(2026,11,12,8),fault=null;
globalThis.Date=class extends RealDate{constructor(...a){super(...(a.length?a:[clock]));}static now(){return clock;}};
const id=i=>'00000000-0000-0000-0000-'+String(i).padStart(12,'0');
let inventory=Array.from({length:25},(_,i)=>({id:id(i),house:'Дом 4.2',price:100,area:40,rooms:1,floor:2}));
let detailPrices=new Map(inventory.map(r=>[r.id,r.price]));
const html=r=>'<tr data-loadobject="'+r.id+'"><td>1</td><td>'+r.house+'</td><td>x</td><td>'+r.floor+'</td><td>x</td><td>'+r.area+'</td><td>'+r.rooms+'</td><td><span class="tprice">'+r.price+' €</span></td></tr>';
globalThis.fetch=async (url,options)=>{
 const u=new URL(String(url));assert.equal(u.hostname,'birby.by');
 const params=new URLSearchParams(options.body);
 if(u.pathname.endsWith('get-number-of-objects-for-pc/'))return new Response(String(inventory.length));
 if(u.pathname.endsWith('get-search-objects-in-building/'))return new Response((params.get('ascdesc')==='DESC'?[...inventory].reverse():inventory).map(html).join(''));
 if(u.pathname.endsWith('get-object-by-tablerow-click/')){
  const objectid=params.get('objectid'), r=inventory.find(x=>x.id===objectid);
  assert.ok(r);
  return new Response(JSON.stringify({id:objectid,object:'Minsk World',vid:'Квартира',Rassrochka10_cena:detailPrices.get(objectid),obschPloschad:r.area,comnat:r.rooms,etaj:r.floor}));
 }
 throw Error('unexpected network request '+u.pathname);
};
const schema={
 bir:"CREATE TABLE bir_objects(id TEXT PRIMARY KEY,house TEXT,listing_json TEXT,detail_json TEXT,first_seen TEXT,last_seen TEXT,present INTEGER,missing_checks INTEGER,detail_fetched_at TEXT); CREATE TABLE bir_events(event_id INTEGER PRIMARY KEY AUTOINCREMENT,object_id TEXT,observed_at TEXT,event_type TEXT,field TEXT,old_value TEXT,new_value TEXT,scan_id TEXT); CREATE TABLE bir_scans(scan_id TEXT PRIMARY KEY,house TEXT,checked_at TEXT,source_count INTEGER,parsed_count INTEGER,status TEXT,error TEXT); CREATE TABLE bir_excluded(id TEXT PRIMARY KEY,project TEXT,type TEXT,first_seen TEXT); CREATE TRIGGER opt_bir_skip_noise_events BEFORE INSERT ON bir_events WHEN (NEW.event_type='detail_changed' AND NEW.field LIKE '%BYN') OR (NEW.event_type='field_changed' AND NEW.field='raw_cells_json') OR (NEW.event_type='listing_changed' AND NEW.field='raw_html') BEGIN SELECT RAISE(IGNORE); END;",
 shared:"CREATE TABLE service_state(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT);"
};
const dbs={},stats={bir:{queries:0,changes:0,rollbacks:0},shared:{queries:0,changes:0,rollbacks:0}};
function open(name,init=false){
 const sql=new DatabaseSync(join(root,name+'.sqlite'));
 if(init)sql.exec(schema[name]);
 function execute(item,mode){
  assert.equal(item.owner,name);
  if(fault?.(name,item,'before'))throw Error('injected '+name+' statement');
  const st=sql.prepare(item.sql);stats[name].queries++;
  if(mode==='all')return {results:st.all(...item.args)};
  const out=st.run(...item.args);stats[name].changes+=Number(out.changes);return out;
 }
 return {sql,adapter:{
  prepare(query){const make=(...args)=>{const item={owner:name,sql:query,args};return {item,all:async()=>execute(item,'all'),run:async()=>execute(item,'run')};};return {...make(),bind:make};},
  async batch(items){assert.ok(items.length&&items.length<=40);sql.exec('BEGIN IMMEDIATE');try{const result=items.map(x=>execute(x.item,'run'));sql.exec('COMMIT');return result;}catch(e){sql.exec('ROLLBACK');stats[name].rollbacks++;throw e;}}
 }};
}
function restart(){for(const n of Object.keys(dbs)){dbs[n].sql.close();dbs[n]=open(n);}}
function env(){return {BIR_DB:dbs.bir.adapter,SHARED_DB:dbs.shared.adapter};}
function rows(n,q,...params){return dbs[n].sql.prepare(q).all(...params);}
function count(n,t){return rows(n,'SELECT COUNT(*) AS n FROM '+t)[0].n;}
async function tick(){clock+=15*60000;return scan(env());}
try{
 for(const n of Object.keys(schema))dbs[n]=open(n,true);
 let called=0;
 await assert.rejects(()=>batches({batch:async()=>{called++;}},[Array(40).fill(1),[1],Array(41).fill(1)]),/oversize/);
 assert.equal(called,0);
 let insertCount=0;
 fault=(n,item)=>n==='bir'&&item.sql.startsWith('INSERT INTO bir_events')&&++insertCount===21;
 await assert.rejects(tick,/injected/);
 assert.equal(count('bir','bir_objects'),20);assert.equal(count('bir','bir_events'),20);
 restart();fault=null;let result=await tick();assert.equal(result.ok,true);
 assert.equal(count('bir','bir_objects'),25);assert.equal(count('bir','bir_events'),25);
 // Update every detail price; one event insert fails after its object update.
 for(const r of inventory)detailPrices.set(r.id,110);
 let once=true;
 fault=(n,item)=>n==='bir'&&item.sql.startsWith('INSERT INTO bir_events')&&item.args[3]==='detail_changed'&&once&&(once=false,true);
 result=await tick();assert.equal(result.detailErrors,1);
 assert.equal(rows('bir',"SELECT COUNT(*) n FROM bir_objects WHERE json_extract(detail_json,'$.Rassrochka10_cena')=110")[0].n,23);
 assert.equal(rows('bir',"SELECT COUNT(*) n FROM bir_events WHERE event_type='detail_changed' AND field='Rassrochka10_cena'")[0].n,23);
 restart();fault=null;result=await tick();assert.equal(result.ok,true);
 assert.equal(rows('bir',"SELECT COUNT(*) n FROM bir_objects WHERE json_extract(detail_json,'$.Rassrochka10_cena')=110")[0].n,25);
 assert.equal(rows('bir',"SELECT COUNT(*) n FROM bir_events WHERE event_type='detail_changed' AND field='Rassrochka10_cena'")[0].n,25);
 // Disappearance and return are one object + history transaction.
 const saved=inventory[0];inventory=inventory.slice(1);
 result=await tick();assert.equal(result.ok,true);
 assert.equal(rows('bir','SELECT present,missing_checks FROM bir_objects WHERE id=?',saved.id)[0].present,1);
 result=await tick();assert.equal(result.ok,true);
 assert.equal(rows('bir','SELECT present FROM bir_objects WHERE id=?',saved.id)[0].present,0);
 inventory=[saved,...inventory];result=await tick();assert.equal(result.ok,true);
 assert.equal(rows('bir','SELECT present FROM bir_objects WHERE id=?',saved.id)[0].present,1);
 const seq=rows('bir',"SELECT event_type,field FROM bir_events WHERE object_id=? ORDER BY event_id",saved.id).map(r=>r.event_type+(r.field?':'+r.field:''));
 assert.deepEqual(seq,['appeared','detail_changed:Rassrochka10_cena','disappeared_from_listing','returned']);
 // Nightly detail progress belongs to shared storage, not Bir storage.
 clock+=15*60000;
 result=await refreshAllDetails(env());assert.equal(result.ok,true);
 const status=JSON.parse(rows('shared',"SELECT value FROM service_state WHERE key='bir_detail_refresh'")[0].value);
 assert.equal(status.status,'ok');assert.equal(status.activeFresh,25);
 assert.equal(count('bir','bir_events'),52);
 assert.equal(rows('bir','PRAGMA integrity_check')[0].integrity_check,'ok');
 assert.equal(rows('shared','PRAGMA integrity_check')[0].integrity_check,'ok');
 console.log(JSON.stringify({stage24_bir:true,objects:25,events:52,price_events:25,disappearance_events:1,return_events:1,rollbacks:stats.bir.rollbacks,stats,production_writes:0,network_requests:0}));
}finally{for(const d of Object.values(dbs))d.sql.close();rmSync(root,{recursive:true,force:true});globalThis.Date=RealDate;}
