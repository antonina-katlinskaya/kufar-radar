// Full-day changing-feed stress replay. Saved actual inventory, controlled synthetic changes; no live source/API.
import assert from 'node:assert/strict';
import {gunzipSync} from 'node:zlib';
import {createHash} from 'node:crypto';
import {join} from 'node:path';
import {readFileSync,copyFileSync} from 'node:fs';
import {scan as legacyScan} from '../../cloudflare-bridge/worker.mjs';
import {DatabaseSync} from 'node:sqlite';
import {execFileSync} from 'node:child_process';
import {NativeBudget,nativeBindings} from './native_overlay.mjs';
import {parent,child,planBridge} from './native_schedule.mjs';
import {scan as birScan} from '../stage24/bir.mjs';
import {scanProfile,scanMarket,drain,drainNative,propose,profileIntervalMinutes} from '../stage24/bridge.mjs';
import {startRpc} from '../stage28/overlay_node.mjs';
import {collect} from './collector_entry.mjs';
import {parseRows} from '../stage24/bir.mjs';
const root=process.argv[2];assert(root&&!process.env.CF_D1_API_TOKEN&&!process.env.CF_ACCOUNT_ID);
const days=Number(process.argv[4]||1);assert(Number.isInteger(days)&&days>=1&&days<=3);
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

const source=new DatabaseSync(process.argv[3],{readOnly:true}),base=new DatabaseSync(join(root,'baseline.sqlite'),{readOnly:true});
const roles=['bir','ads','bridge','shared'];const physical=Object.fromEntries(roles.map(r=>[r,new DatabaseSync(join(root,r+'.sqlite'))]));
const baseTables=base.prepare("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'stage29_%'").all().map(r=>r.name);
const meta={};const roleOf=t=>t.startsWith('bir_')?'bir':t==='kufar_ads_live'||t==='kufar_bridge_events'||t==='pending_proposals'?'ads':t.startsWith('kufar_')||t==='proposal_applied_versions'?'bridge':'shared';
const seq=new Map(base.prepare('SELECT name,seq FROM sqlite_sequence').all().map(r=>[r.name,r.seq]));
for(const t of [...baseTables,'pending_proposals','proposal_applied_versions']){
 const role=roleOf(t),isBase=baseTables.includes(t),src=isBase?base:physical[role];
 const cols=src.prepare('PRAGMA table_info("'+t+'")').all();
 const triggers=isBase?base.prepare("SELECT sql FROM sqlite_schema WHERE type='trigger' AND tbl_name=? AND name NOT LIKE 'stage29_%'").all(t).map(r=>r.sql):[];
 meta[t]={role,base:isBase,cols:cols.map(r=>r.name),pk:cols.filter(r=>r.pk).sort((a,b)=>a.pk-b.pk).map(r=>r.name),seq:seq.get(t)??null,triggers};
 for(const sql of triggers){
  const actual=physical[role].prepare("SELECT sql FROM sqlite_schema WHERE type='trigger' AND tbl_name=? AND sql=?").get(t,sql);
  if(!actual)throw Error('Missing installed native guard '+t);
 }
}
let fault=null;
function binding(db,readonly=false){
 return {prepare(sql){return {bind:(...params)=>({sql,params})}},async batch(items){
  db.exec('BEGIN');try{
   const out=[];
   for(const {sql,params} of items){
    if(fault?.(sql,params))throw Error('injected native failure');
    if(/^SELECT\b/i.test(sql)){
     const rows=db.prepare(sql).all(...params).map(r=>({...r}));
     const plan=db.prepare('EXPLAIN QUERY PLAN '+sql).all(...params);
     let reads=Math.max(1,rows.length,params.length);
     for(const p of plan){
      const m=p.detail.match(/^SCAN (\w+)(?: USING .*?)?$/);
      if(m&&!['CONSTANT','sqlite_schema'].includes(m[1])&&!p.detail.includes('USING')){
       try{reads=Math.max(reads,db.prepare('SELECT COUNT(*) AS n FROM "'+m[1]+'"').get().n);}catch{}
      }
     }
     out.push({success:true,results:rows,meta:{rows_read:reads,rows_written:0}});
    }else{
     if(readonly)throw Error('Unexpected base write');
     const before=db.prepare('SELECT total_changes() AS n').get().n;db.prepare(sql).run(...params);out.push({success:true,results:[],meta:{rows_read:0,rows_written:db.prepare('SELECT total_changes() AS n').get().n-before}});
    }
   }
   db.exec('COMMIT');return out;
  }catch(e){db.exec('ROLLBACK');throw e;}
 }};
}
const bindings=Object.fromEntries(roles.map(r=>[r,binding(physical[r])])),bb=binding(base,true);
const fresh=()=>{const budget=new NativeBudget(40);return {budget,env:{...nativeBindings(bb,bindings,meta,budget),STAGE29_NATIVE_BATCH_DETAILS:true}};};
const stock=source.prepare('SELECT id,listing_json,detail_json FROM bir_objects WHERE present=1').all();
for(const row of stock){inventory.set(row.id,JSON.parse(row.listing_json).raw_html);details.set(row.id,JSON.parse(row.detail_json));}
assert.equal(stock.length,1049);
const profiles=source.prepare("SELECT profile_id FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id").all();
for(const row of source.prepare("SELECT profile_id,cursor,page_number FROM kufar_bridge_state").all())initialCursor.set(String(row.profile_id),row);
let total=0;
for(const {profile_id} of profiles){
 const rows=source.prepare("SELECT ad_id,raw_json,list_time FROM kufar_ads_live WHERE profile_id=? AND present=1 ORDER BY list_time DESC,ad_id").all(profile_id);
 const feed=rows.map(makeRaw);feeds.set(String(profile_id),feed);total+=feed.length;
}
assert.equal(total,5917);
market=[...feeds.values()].flat().filter(a=>a.company_ad).slice(0,270);
clock=Date.parse(source.prepare("SELECT MAX(checked_at) AS latest FROM bir_scans WHERE status='ok'").get().latest)+24*3600000;

const oldPath=join(root,'stress-legacy.sqlite');copyFileSync(process.argv[3],oldPath);
const old=new DatabaseSync(oldPath),oldBinding=binding(old);
const oldMeter={calls:0,reads:0,writes:0};
const control={prepare(sql){
 function stmt(...params){const statement={sql,params};return {statement,all:async()=>({results:(await runOld([statement]))[0].results}),first:async()=>(await runOld([statement]))[0].results[0]??null,run:async()=>{await runOld([statement]);return {success:true};}};}
 return {...stmt(),bind:stmt};
},batch:async xs=>runOld(xs.map(x=>x.statement))};
async function runOld(items){
 const out=await oldBinding.batch(items);oldMeter.calls++;
 for(const x of out){oldMeter.reads+=x.meta.rows_read;oldMeter.writes+=x.meta.rows_written;}
 return out;
}
const cfg=JSON.parse(readFileSync(join(root,'config.json')));
const workerEnv={BASELINE:bb,BIR_DELTA:bindings.bir,ADS_DELTA:bindings.ads,BRIDGE_DELTA:bindings.bridge,SHARED_DELTA:bindings.shared,STAGE29_NATIVE_ENABLED:'1',NATIVE_INTERNAL_TOKEN:'fixture-internal',BRIDGE_SCAN_TOKEN:'fixture-bridge'};
const workerChild=child(cfg,meta),workerParent=parent('bridge',cfg,meta);
const newMeter={calls:0,reads:0,writes:0,childInvocations:0,maxChildCalls:0,maxChildReads:0,maxChildWrites:0};
let failures=0,queueMax=0,attemptedChanges=0,attemptedMatching=0,oldProfiles=0,newProfiles=0,oldPages=0,newPages=0;
const touched=new Map();
workerEnv.NATIVE_CHILD={fetch:async req=>{
 const v=await workerChild.fetch(req,workerEnv),data=await v.clone().json(),u=data.usage;
 newMeter.childInvocations++;
 if(!data.ok)failures++;
 if(u){for(const k of ['calls','reads','writes'])newMeter[k]+=u[k];newMeter.maxChildCalls=Math.max(newMeter.maxChildCalls,u.calls);newMeter.maxChildReads=Math.max(newMeter.maxChildReads,u.reads);newMeter.maxChildWrites=Math.max(newMeter.maxChildWrites,u.writes);}
 return v;
}};
const originalAddresses=new Map();
const start=Math.floor(clock/86400000)*86400000+120000;
clock=start;
const beforeEvent=old.prepare("SELECT MAX(event_id) AS n FROM kufar_bridge_events").get().n;
const daily=[];let last={old:{...oldMeter},native:{...newMeter},profiles:0,source:0};
const warns=console.warn;console.warn=()=>{};
try{
 for(let i=0;i<96*days;i++){
  // At least the historic peak load is targeted: four price updates and two
  // of those also change address per due profile. No invented source history.
  for(const {profile_id} of profiles){
   if(i%(profileIntervalMinutes(profile_id)/15)!==0)continue;
   const candidates=feeds.get(String(profile_id)).slice(0,45).filter(a=>(a.calculator||[]).some(p=>p.currency==='EUR'&&Number(p.price)>0));
   // Each day touches a different subset of the first page to grow the delta.
   const offset=Math.floor(i/96)*4;
   const changing=candidates.length>=offset+4?candidates.slice(offset,offset+4):candidates.slice(0,4);
   for(const [j,a] of changing.entries()){
    const price=a.calculator.find(p=>p.currency==='EUR');
    price.price=String(Number(price.price)+10000);
    attemptedChanges++;
    if(j<2){
     const address=(a.account_parameters||[]).find(p=>p.p==='address');
     if(address){
      const id=String(a.ad_id);
      if(!originalAddresses.has(id))originalAddresses.set(id,Array.isArray(address.v)?address.v[0]:address.v);
      const next=String(originalAddresses.get(id)||'')+(i%2?' тест Б':' тест А');
      if(Array.isArray(address.v))address.v[0]=next;else address.v=next;
      attemptedMatching++;
     }
    }
    touched.set(String(a.ad_id),a);
   }
  }
  const oldStart=intercepted.kufar;
  const a=await legacyScan({BIR_DB:control});
  assert(a.ok&&a.market&&a.profilesTotal===25,'Legacy changing workload failed');
  oldProfiles+=a.selectedProfiles;oldPages+=intercepted.kufar-oldStart;
  const newStart=intercepted.kufar;
  let task;
  await workerParent.scheduled({cron:'2,17,32,47 * * * *',scheduledTime:clock},workerEnv,{waitUntil(p){task=p;}});
  const b=await task;
  assert(b.ok&&b.market&&b.profilesTotal===25,'Native changing workload failed: '+JSON.stringify(b.failures||[]));
  assert.equal(b.selectedProfiles,a.selectedProfiles);
  newProfiles+=b.selectedProfiles;newPages+=intercepted.kufar-newStart;
  for(const k of ['calls','reads','writes'])newMeter[k]+=b.parentUsage[k];
  const pending=physical.ads.prepare('SELECT COUNT(*) AS n FROM pending_proposals').get().n;
  queueMax=Math.max(queueMax,pending);
  assert.equal(pending,0,'Pending proposals after completed slot');
  clock+=15*60000;
  if((i+1)%96===0){
   const day=(i+1)/96,from=new Date(start+(day-1)*86400000).toISOString(),until=new Date(start+day*86400000).toISOString();
   const counts=db=>({groups:db.prepare('SELECT COUNT(*) AS n FROM (SELECT ad_id,scan_id FROM kufar_bridge_events WHERE observed_at>=? AND observed_at<? GROUP BY ad_id,scan_id)').get(from,until).n,events:db.prepare('SELECT COUNT(*) AS n FROM kufar_bridge_events WHERE observed_at>=? AND observed_at<?').get(from,until).n});
   const a=counts(old),b=counts(physical.ads);assert.deepEqual(b,a,'Daily event counts differ');
   assert(b.groups>=2000,'Insufficient daily changing workload');
   const delta=(now,prev)=>Object.fromEntries(['calls','reads','writes'].map(k=>[k,now[k]-prev[k]]));
   const previous=delta(oldMeter,last.old),next=delta(newMeter,last.native);
   const report={day,profiles:newProfiles-last.profiles,source_requests:oldPages-last.source,events:b.events,groups:b.groups,old:previous,native:next,read_proxy_delta:next.reads-previous.reads,logical_write_delta:next.writes-previous.writes,delta_ads:physical.ads.prepare('SELECT COUNT(*) AS n FROM kufar_ads_live').get().n,delta_events:physical.ads.prepare('SELECT COUNT(*) AS n FROM kufar_bridge_events').get().n,queue_remaining:pending,billed_d1_usage:false};
   assert.equal(report.profiles,792);daily.push(report);
   console.log('STAGE29_MATURE_DAY '+JSON.stringify(report));
   last={old:{...oldMeter},native:{...newMeter},profiles:newProfiles,source:oldPages};
  }
  if((i+1)%24===0)console.log('STAGE29_CHANGING_PROGRESS '+JSON.stringify({ticks:i+1,profiles:newProfiles,attemptedChanges,attemptedMatching,queue:pending,proxyReads:newMeter.reads,logicalWrites:newMeter.writes}));
 }
 assert.equal(oldProfiles,792*days);assert.equal(newProfiles,792*days);assert.equal(daily.length,days);assert.equal(oldPages,newPages);assert.equal(failures,0);
 const d=physical.ads,baseGet=base.prepare('SELECT ad_id,price_eur,address,present FROM kufar_ads_live WHERE ad_id=?'),newGet=d.prepare('SELECT ad_id,price_eur,address,present FROM kufar_ads_live WHERE ad_id=?'),oldGet=old.prepare('SELECT ad_id,price_eur,address,present FROM kufar_ads_live WHERE ad_id=?');
 let actualTouched=0;
 for(const id of touched.keys()){
  const x=oldGet.get(id),y=newGet.get(id)||baseGet.get(id);
  assert.deepEqual(y,x,'Current price/address differs');
  actualTouched++;
 }
 const since=new Date(start).toISOString();
 const groupSQL="SELECT COUNT(*) AS n FROM (SELECT ad_id,scan_id FROM kufar_bridge_events WHERE observed_at>=? GROUP BY ad_id,scan_id)";
 const eventSQL="SELECT COUNT(*) AS n FROM kufar_bridge_events WHERE observed_at>=?";
 const groups={old:old.prepare(groupSQL).get(since).n,native:d.prepare(groupSQL).get(since).n};
 const events={old:old.prepare(eventSQL).get(since).n,native:d.prepare(eventSQL).get(since).n};
 const duplicate=d.prepare("SELECT COUNT(*) AS n FROM (SELECT ad_id,scan_id,event_type,field,COUNT(*) AS n FROM kufar_bridge_events WHERE observed_at>=? GROUP BY ad_id,scan_id,event_type,field HAVING COUNT(*)>1)").get(since).n;
 assert.equal(duplicate,0);assert(groups.native>=2000*days,'Not enough changing ad groups');assert.equal(groups.old,groups.native);assert.equal(events.old,events.native);
 assert.equal(physical.shared.prepare('SELECT COUNT(*) AS n FROM cutover_owners').get().n,0);
 const remaining=physical.ads.prepare('SELECT COUNT(*) AS n FROM pending_proposals').get().n;
 assert(remaining===0);
 console.log('STAGE29_CHANGING_DAY '+JSON.stringify({days,ticks:96*days,profile_runs:newProfiles,market_runs:96*days,source_requests:oldPages,attempted_changes:attemptedChanges,attempted_matching_changes:attemptedMatching,distinct_touched_ads:actualTouched,matching_current_values:true,groups,events,duplicates:duplicate,queue_max_after_tick:queueMax,queue_remaining:remaining,old:oldMeter,native:newMeter,read_proxy_delta:newMeter.reads-oldMeter.reads,logical_write_delta:newMeter.writes-oldMeter.writes,simulated_changes_not_historical_reconstruction:true,billed_d1_usage:false,production_writes:0}));
}finally{console.warn=warns;old.close();source.close();base.close();for(const d of Object.values(physical))d.close();globalThis.Date=RealDate;globalThis.setTimeout=realTimeout;}
