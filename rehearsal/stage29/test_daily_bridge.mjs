// Full-day stable-feed replay, actual original and overlay bridge workers.
// Local SQLite read proxy, NOT D1 billing or historical source reconstruction.
import assert from 'node:assert/strict';
import {gunzipSync} from 'node:zlib';
import {createHash} from 'node:crypto';
import {join} from 'node:path';
import {readFileSync,copyFileSync} from 'node:fs';
import {DatabaseSync} from 'node:sqlite';
import {scan as legacyScan} from '../../cloudflare-bridge/worker.mjs';
import {startRpc} from '../stage28/overlay_node.mjs';
import {collect} from './collector_entry.mjs';
import {parseRows} from '../stage24/bir.mjs';
const root=process.argv[2];assert(root&&!process.env.CF_D1_API_TOKEN&&!process.env.CF_ACCOUNT_ID);
const RealDate=Date,realTimeout=setTimeout;let clock=Date.now();
globalThis.Date=class extends RealDate{constructor(...a){super(...(a.length?a:[clock]));}static now(){return clock;}};
globalThis.setTimeout=(fn,_ms,...args)=>realTimeout(fn,0,...args);
const rpcFor=kind=>startRpc(['-m','rehearsal.stage29.runtime_fixture','serve',root,kind]);
const query=(rpc,role,sql,params=[])=>rpc.call({op:'query',role,sql,params});
const makeRaw=row=>{
 let raw=JSON.parse(row.raw_json);
 if(raw._radar_raw_ref)throw Error('Unexpected active archive reference');
 if(raw._radar_raw_v===1){
  const bytes=gunzipSync(Buffer.from(raw._radar_raw_gzip,'base64'));
  assert.equal(createHash('sha256').update(bytes).digest('hex'),raw._radar_raw_sha256);
  raw=JSON.parse(bytes.toString('utf8'));
 }
 assert.equal(String(raw.ad_id),String(row.ad_id));return raw;
};
let intercepted={bir:0,kufar:0},inventory=new Map(),details=new Map(),feeds=new Map(),market=[],initialCursor=new Map();
function feedPage(arr,token,key){
 let page=0;
 if(token){
  if(token.startsWith('fixture:'))page=Number(token.split(':')[1]);
  else if(token===initialCursor.get(key)?.cursor)page=Math.max(1,(initialCursor.get(key)?.page_number||2)-1);
  else throw Error('Unrecognized fixture cursor');
 }
 assert(Number.isInteger(page)&&page>=0);
 const start=page*45,next=start+45<arr.length?'fixture:'+(page+1):null;
 return {ads:arr.slice(start,start+45),total:arr.length,pagination:{pages:next?[{label:'next',token:next}]:[]}};
}
globalThis.fetch=async (input,opts={})=>{
 const u=new URL(String(input));
 if(u.hostname==='birby.by'){
  intercepted.bir++;
  const p=new URLSearchParams(opts.body);
  if(u.pathname.endsWith('get-number-of-objects-for-pc/'))return new Response(String(inventory.size));
  if(u.pathname.endsWith('get-search-objects-in-building/')){
   const rows=[...inventory.values()];if(p.get('ascdesc')==='DESC')rows.reverse();
   return new Response(rows.join(''));
  }
  if(u.pathname.endsWith('get-object-by-tablerow-click/')){
   const d=details.get(p.get('objectid'));assert(d,'Missing detail fixture');return new Response(JSON.stringify(d));
  }
 }
 if(u.hostname==='cre-api.kufar.by'){
  intercepted.kufar++;
  const p=u.searchParams.get('atid')||'market';
  assert(p==='market'||feeds.has(p),'Unknown profile fixture');
  return new Response(JSON.stringify(feedPage(p==='market'?market:feeds.get(p),u.searchParams.get('cursor'),p)));
 }
 throw Error('External source access forbidden');
};

assert(process.env.STAGE29_LOCAL_METER==='1');
const sourcePath=process.argv[3];assert(sourcePath);
const source=new DatabaseSync(sourcePath,{readOnly:true});
const profiles=source.prepare("SELECT profile_id FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id").all();
assert.equal(profiles.length,25);
for(const row of source.prepare("SELECT profile_id,cursor,page_number FROM kufar_bridge_state").all())initialCursor.set(String(row.profile_id),row);
let total=0;
for(const {profile_id} of profiles){
 const rows=source.prepare("SELECT ad_id,raw_json,list_time FROM kufar_ads_live WHERE profile_id=? AND present=1 ORDER BY list_time DESC,ad_id").all(profile_id);
 const feed=rows.map(makeRaw);feeds.set(String(profile_id),feed);total+=feed.length;
}
assert.equal(total,5917);
market=[...feeds.values()].flat().filter(a=>a.company_ad).slice(0,270);
assert.equal(market.length,270);
const stamp=source.prepare("SELECT MAX(last_success_at) AS latest FROM kufar_bridge_state").get().latest;
clock=Date.parse(stamp)+24*3600000;
clock=Math.floor(clock/86400000)*86400000+2*60000;
if(clock<Date.parse(stamp)+3600000)clock+=86400000;
source.close();
const oldPath=join(root,'legacy-control.sqlite');copyFileSync(sourcePath,oldPath);
const c=new DatabaseSync(oldPath);
const old={local_queries:0,local_rows_returned:0,local_row_changes:0,read_proxy:0,bytes_returned:0};
function read(sql,p){
 old.local_queries++;
 const plan=c.prepare("EXPLAIN QUERY PLAN "+sql).all(...p).map(x=>x.detail);
 const rows=c.prepare(sql).all(...p);let visits=Math.max(1,rows.length,p.length);
 for(const x of plan){
  const m=x.match(/^SCAN (\w+)(?: USING .*?)?$/);
  if(m&&!['CONSTANT','sqlite_schema'].includes(m[1])&&!x.includes('USING')){
   try{visits=Math.max(visits,c.prepare('SELECT COUNT(*) AS n FROM "'+m[1]+'"').get().n);}catch{}
  }
 }
 old.local_rows_returned+=rows.length;old.read_proxy+=visits;old.bytes_returned+=Buffer.byteLength(JSON.stringify(rows));
 return rows;
}
function write(items){
 old.local_queries++;
 const before=c.prepare('SELECT total_changes() AS n').get().n;
 c.exec('BEGIN');
 try{for(const x of items)c.prepare(x.sql).run(...x.params);c.exec('COMMIT');}
 catch(e){c.exec('ROLLBACK');throw e;}
 old.local_row_changes+=c.prepare('SELECT total_changes() AS n').get().n-before;
 return {success:true};
}
const oldDB={prepare(sql){function stmt(...params){const statement={sql,params};return {statement,all:async()=>({results:read(sql,params)}),first:async()=>read(sql,params)[0]??null,run:async()=>write([statement])};}return {...stmt(),bind:stmt};},batch:async xs=>write(xs.map(x=>x.statement))};
let newMetrics={},oldSelected=0,newSelected=0,oldMarket=0,newMarket=0,oldPages=0,newPages=0;
const warns=console.warn;console.warn=()=>{};
try{
 for(let i=0;i<96;i++){
  const before=intercepted.kufar;
  const a=await legacyScan({BIR_DB:oldDB});
  assert(a.ok&&a.market&&a.profilesTotal===25,'Legacy replay failed');
  oldSelected+=a.selectedProfiles;oldMarket++;oldPages+=intercepted.kufar-before;
  const rpc=rpcFor('bridge');const begin=intercepted.kufar;
  try{
   const b=await collect(rpc,'bridge');
   assert(b.result.ok&&b.result.market&&b.result.profilesTotal===25,'Sparse replay failed');
   assert.equal(b.result.selectedProfiles,a.selectedProfiles);
   newSelected+=b.result.selectedProfiles;newMarket++;newPages+=intercepted.kufar-begin;
   const usage=await rpc.call({op:'metrics'});
   for(const [role,m] of Object.entries(usage)){
    newMetrics[role]??={};
    for(const [k,v] of Object.entries(m))newMetrics[role][k]=(newMetrics[role][k]||0)+v;
   }
  }finally{await rpc.close();}
  clock+=15*60000;
  if((i+1)%24===0)console.log('STAGE29_DAILY_PROGRESS '+JSON.stringify({ticks:i+1,profiles:newSelected,market:newMarket}));
 }
 assert.equal(oldSelected,792);assert.equal(newSelected,792);
 assert.equal(oldMarket,96);assert.equal(newMarket,96);
 const combined={};for(const m of Object.values(newMetrics))for(const [k,v] of Object.entries(m))combined[k]=(combined[k]||0)+v;
 console.log('STAGE29_DAILY_BRIDGE '+JSON.stringify({ticks:96,profile_runs:newSelected,market_runs:newMarket,saved_active_ads:total,market_fixture_ads:market.length,legacy_source_requests:oldPages,overlay_source_requests:newPages,legacy:old,overlay:combined,per_role:newMetrics,read_proxy_delta:combined.read_proxy-old.read_proxy,logical_write_delta:combined.local_row_changes-old.local_row_changes,stable_feed_only:true,billed_d1_usage:false,production_writes:0}));
}finally{console.warn=warns;c.close();globalThis.Date=RealDate;globalThis.setTimeout=realTimeout;}
