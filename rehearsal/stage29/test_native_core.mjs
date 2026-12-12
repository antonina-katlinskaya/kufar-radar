// Native D1 binding integration on restored real snapshot and saved site fixtures.
import assert from 'node:assert/strict';
import {gunzipSync} from 'node:zlib';
import {createHash} from 'node:crypto';
import {join} from 'node:path';
import {readFileSync} from 'node:fs';
import {DatabaseSync} from 'node:sqlite';
import {execFileSync} from 'node:child_process';
import {NativeBudget,nativeBindings} from './native_overlay.mjs';
import {parent,child,planBridge} from './native_schedule.mjs';
import {scan as birScan} from '../stage24/bir.mjs';
import {scanProfile,scanMarket,drain,drainNative,propose} from '../stage24/bridge.mjs';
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
     out.push({success:true,results:rows,meta:{rows_read:Math.max(rows.length,params.length),rows_written:0}});
    }else{
     if(readonly)throw Error('Unexpected base write');
     const result=db.prepare(sql).run(...params);out.push({success:true,results:[],meta:{rows_read:0,rows_written:Number(result.changes)}});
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
const warns=console.warn;console.warn=()=>{};
try{
 // Verify an original guard on a baseline-only ad. No-op must not duplicate
 // it in delta. Then genuine update, deletion and reappearance.
 const t='kufar_ads_live';const id=base.prepare("SELECT ad_id FROM kufar_ads_live WHERE present=1 AND price_byn IS NOT NULL AND price_eur IS NOT NULL ORDER BY ad_id LIMIT 100").all().find(r=>!physical.ads.prepare("SELECT 1 FROM kufar_ads_live WHERE ad_id=?").get(r.ad_id)).ad_id;
 let {env,budget}=fresh(),d=env.ADS_DB;
 const prior=await d.prepare('SELECT * FROM kufar_ads_live WHERE ad_id=?').bind(id).first();
 await d.prepare('UPDATE kufar_ads_live SET price_byn=? WHERE ad_id=?').bind(prior.price_byn+100,id).run();
 assert.equal((await d.prepare('SELECT price_byn FROM kufar_ads_live WHERE ad_id=?').bind(id).first()).price_byn,prior.price_byn);
 assert(!physical.ads.prepare('SELECT 1 FROM kufar_ads_live WHERE ad_id=?').get(id));
 // Fail a transaction after the first real row mutation; the baseline seed,
 // revision and change must roll back together.
 fault=(sql)=>sql.startsWith('INSERT INTO kufar_bridge_events');
 await assert.rejects(d.batch([d.prepare('UPDATE kufar_ads_live SET price_eur=? WHERE ad_id=?').bind(prior.price_eur+100,id),d.prepare('INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)').bind(id,new Date().toISOString(),'field_changed','price_eur',String(prior.price_eur),String(prior.price_eur+100),'fixture')]),/injected/);
 fault=null;
 assert(!physical.ads.prepare('SELECT 1 FROM kufar_ads_live WHERE ad_id=?').get(id));
 assert.equal((await d.prepare('SELECT price_eur FROM kufar_ads_live WHERE ad_id=?').bind(id).first()).price_eur,prior.price_eur);
 // A current delta row must not trigger a baseline read. Check the same
 // row via Python writer and then native writer again on the guarded files.
 const stamp=new Date(clock+1000).toISOString();
 ({env,budget}=fresh());d=env.ADS_DB;
 await d.batch([d.prepare('UPDATE kufar_ads_live SET price_eur=?,observed_at=? WHERE ad_id=?').bind(prior.price_eur+10,stamp,id),
  d.prepare('INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)').bind(id,stamp,'field_changed','price_eur',String(prior.price_eur),String(prior.price_eur+10),'mixed-native-one')]);
 ({env,budget}=fresh());d=env.ADS_DB;
 assert.equal((await d.prepare('SELECT price_eur FROM kufar_ads_live WHERE ad_id=?').bind(id).first()).price_eur,prior.price_eur+10);
 assert.equal(budget.calls,1);
 const firstSeq=physical.ads.prepare("SELECT event_id FROM kufar_bridge_events WHERE scan_id='mixed-native-one'").get().event_id;
 const py=JSON.parse(execFileSync('python',['-m','rehearsal.stage29.test_mixed_mutation',root,id,String(prior.price_eur+10),String(prior.price_eur+20),stamp],{encoding:'utf8'}));
 assert(py.ok&&py.owner_released);
 ({env,budget}=fresh());d=env.ADS_DB;
 assert.equal((await d.prepare('SELECT price_eur FROM kufar_ads_live WHERE ad_id=?').bind(id).first()).price_eur,prior.price_eur+20);
 assert.equal(budget.calls,1);
 const secondSeq=physical.ads.prepare("SELECT event_id FROM kufar_bridge_events WHERE scan_id='mixed-python'").get().event_id;
 await d.batch([d.prepare('UPDATE kufar_ads_live SET price_eur=?,observed_at=? WHERE ad_id=?').bind(prior.price_eur+30,stamp,id),
  d.prepare('INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)').bind(id,stamp,'field_changed','price_eur',String(prior.price_eur+20),String(prior.price_eur+30),'mixed-native-two')]);
 const thirdSeq=physical.ads.prepare("SELECT event_id FROM kufar_bridge_events WHERE scan_id='mixed-native-two'").get().event_id;
 assert.equal(secondSeq,firstSeq+1);assert.equal(thirdSeq,secondSeq+1);
 const otherId=base.prepare("SELECT ad_id FROM kufar_ads_live WHERE ad_id<>? ORDER BY ad_id LIMIT 1").get(id).ad_id;
 ({env,budget}=fresh());d=env.ADS_DB;
 const combined=(await d.prepare('SELECT ad_id,price_eur FROM kufar_ads_live WHERE ad_id IN (?,?,?,?)').bind(id,otherId,id,'stage29-no-row').all()).results;
 assert.equal(combined.length,2);assert.equal(combined.find(r=>r.ad_id===id).price_eur,prior.price_eur+30);assert(budget.calls<=2);
 const deletedId=base.prepare("SELECT ad_id FROM kufar_ads_live WHERE ad_id<>? AND ad_id<>? ORDER BY ad_id LIMIT 1").get(id,otherId).ad_id;
 ({env,budget}=fresh());d=env.ADS_DB;
 const originalDeleted=await d.prepare('SELECT * FROM kufar_ads_live WHERE ad_id=?').bind(deletedId).first();
 assert(originalDeleted);
 await d.prepare('DELETE FROM kufar_ads_live WHERE ad_id=?').bind(deletedId).run();
 ({env,budget}=fresh());d=env.ADS_DB;
 assert.equal(await d.prepare('SELECT * FROM kufar_ads_live WHERE ad_id=?').bind(deletedId).first(),null);assert.equal(budget.calls,1);
 const cols=meta.kufar_ads_live.cols;
 await d.prepare('INSERT INTO kufar_ads_live('+cols.join(',')+') VALUES('+cols.map(()=>'?').join(',')+')').bind(...cols.map(k=>originalDeleted[k])).run();
 assert.deepEqual(await d.prepare('SELECT * FROM kufar_ads_live WHERE ad_id=?').bind(deletedId).first(),originalDeleted);
 assert.equal(base.prepare('SELECT price_eur FROM kufar_ads_live WHERE ad_id=?').get(id).price_eur,prior.price_eur);
 console.log('STAGE29_NATIVE_POINT_MIXED '+JSON.stringify({delta_only_calls:1,tombstone_only_calls:1,mixed_key_calls_max:2,three_consecutive_events:true,native_python_native:true,original_fx_guard_preserved:true,baseline_unchanged:true,production_writes:0}));
 // The actual source code with native physical bindings and per-child budget.
 ({env,budget}=fresh());
 const bir=await birScan(env);assert(bir.ok&&bir.parsed===1049&&bir.details===24&&bir.detailErrors===0);
 const birMetrics={calls:budget.calls,source_requests:intercepted.bir,writes:budget.writes};
 let runs=[],sourceCalls=0;
 for(const {profile_id} of profiles){
  ({env,budget}=fresh());let before=intercepted.kufar;
  const result=await scanProfile(env,profile_id);
  runs.push({calls:budget.calls,writes:budget.writes,fetched:result.fetched});sourceCalls+=intercepted.kufar-before;
 }
 ({env,budget}=fresh());const before=intercepted.kufar,marketResult=await scanMarket(env);assert(marketResult.fetched>=135);
 const marketMetrics={calls:budget.calls,source_requests:intercepted.kufar-before,writes:budget.writes};
 // A real matching job must persist both proposal version and acknowledgement.
 const pending=physical.ads.prepare('SELECT ad_id FROM pending_proposals LIMIT 1').get();
 if(!pending){
  const row=source.prepare("SELECT ad_id,area,rooms,floor,address FROM kufar_ads_live WHERE present=1 AND area IS NOT NULL AND rooms IS NOT NULL AND floor IS NOT NULL LIMIT 1").get();
  const payload={id:row.ad_id,area:row.area,rooms:row.rooms,floor:row.floor,address:row.address,raw_json:'{"category":"1010"}'};
  const now=new Date().toISOString();
  ({env,budget}=fresh());await env.ADS_DB.prepare('INSERT INTO pending_proposals(ad_id,version,payload) VALUES(?,?,?)').bind(row.ad_id,now,JSON.stringify(payload)).run();
 }
 ({env,budget}=fresh());const recovery=await drain(env,1);assert.equal(recovery.processed,1);
 // Compare native grouped matching against the original one-job function
 // on an independent copy of the exact target state. IDs are synthetic.
 const clonePath=join(root,'reference-bridge.sqlite');
 physical.bridge.prepare('VACUUM INTO ?').run(clonePath);
 const refBridge=new DatabaseSync(clonePath);
 let batchCalls,referenceCalls=0;
 try{
  const fixtures=source.prepare("SELECT ad_id,area,rooms,floor,address FROM kufar_ads_live WHERE present=1 AND area IS NOT NULL AND rooms IS NOT NULL AND floor IS NOT NULL ORDER BY ad_id LIMIT 20").all();
  assert.equal(fixtures.length,20);
  const stamp='2000-01-01T00:00:00Z'; // fixtures sort before any current jobs
  const jobs=fixtures.map((r,i)=>({id:'stage29-native-batch-'+i,area:r.area,rooms:r.rooms,floor:r.floor,address:r.address,raw_json:JSON.stringify({category:i%5===0?'1050':'1010'})}));
  for(const payload of jobs)physical.ads.prepare("INSERT INTO pending_proposals(ad_id,version,payload) VALUES(?,?,?)").run(payload.id,stamp,JSON.stringify(payload));
  for(const payload of jobs){
   const b=new NativeBudget(40),reference=nativeBindings(bb,{...bindings,bridge:binding(refBridge)},meta,b);
   await propose(reference.BIR_DB,reference.BRIDGE_DB,payload,stamp);referenceCalls+=b.calls;
  }
  ({env,budget}=fresh());
  const grouped=await drainNative(env,20);
  assert.equal(grouped.processed,20);batchCalls=budget.calls;
  const query="SELECT ad_id,proposed_bir_id,level,candidate_count,address_count,area,rooms,floor,address,computed_at FROM kufar_match_proposals WHERE ad_id LIKE 'stage29-native-batch-%' ORDER BY ad_id";
  assert.deepEqual(physical.bridge.prepare(query).all(),refBridge.prepare(query).all());
  const versionQuery="SELECT ad_id,version FROM proposal_applied_versions WHERE ad_id LIKE 'stage29-native-batch-%' ORDER BY ad_id";
  assert.deepEqual(physical.bridge.prepare(versionQuery).all(),refBridge.prepare(versionQuery).all());
  assert.equal(physical.ads.prepare("SELECT COUNT(*) AS n FROM pending_proposals WHERE ad_id LIKE 'stage29-native-batch-%'").get().n,0);
  assert(batchCalls<referenceCalls&&batchCalls<=40);
  console.log('STAGE29_NATIVE_MATCH_BATCH '+JSON.stringify({jobs:20,reference_calls:referenceCalls,grouped_calls:batchCalls,exact_proposals:true,exact_versions:true,all_acknowledged:true,production_writes:0}));
 }finally{refBridge.close();}
 // A full-capacity scheduler tick cannot truncate profiles or reduce the
 // original 100-job queue cap to fit the 32-invocation chain.
 const allDue=profiles.map(p=>({...p,last_success_at:null}));
 let calls=0;
 const stress=await planBridge(allDue,async(op,arg)=>{calls++;return {ok:true,result:op==='drain'?{processed:20,limitReached:true}:{fixture:true}};},clock);
 assert.equal(stress.selectedProfiles,25);assert.equal(stress.proposalRecovery.processed,100);assert.equal(calls,31);
 let over=0;
 await assert.rejects(planBridge([...allDue,{profile_id:'123456789',last_success_at:null}],async()=>{over++;return {ok:true};},clock),/capacity/);assert.equal(over,0);
 // Actual parent and actual child run over the real saved-data bindings.
 // The service transport is simulated locally; no public endpoint/dispatch.
 const cfg=JSON.parse(readFileSync(join(root,'config.json')));
 const workerEnv={BASELINE:bb,BIR_DELTA:bindings.bir,ADS_DELTA:bindings.ads,BRIDGE_DELTA:bindings.bridge,SHARED_DELTA:bindings.shared,STAGE29_NATIVE_ENABLED:'1',NATIVE_INTERNAL_TOKEN:'fixture-internal',BIR_SCAN_TOKEN:'fixture-bir',BRIDGE_SCAN_TOKEN:'fixture-bridge'};
 // Reject native admission if the physical original guard was removed.
 const guard=physical.ads.prepare("SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND tbl_name='kufar_ads_live' LIMIT 1").get();
 assert(guard);physical.ads.exec('DROP TRIGGER "'+guard.name.replaceAll('"','""')+'"');
 const guardedParent=parent('bridge',cfg,meta);
 workerEnv.NATIVE_CHILD={fetch:()=>{throw Error('Missing guard must block before child');}};
 try{
  const blocked=await guardedParent.fetch(new Request('https://fixture.invalid/scan',{method:'POST',headers:{authorization:'Bearer fixture-bridge'}}),workerEnv);
  assert.equal(blocked.status,503);assert.match((await blocked.json()).error,/native SQL guards/);
 }finally{physical.ads.exec(guard.sql);}
 // Child scope must fail before source requests if a required role identity
 // differs; an unused role must not be queried by that child.
 const scopeOwner='bridge:native:scope-fixture';
 physical.shared.prepare("INSERT INTO cutover_owners(run_id,epoch,mode) VALUES(?,?,'overlay')").run(scopeOwner,cfg.epoch);
 const scopeReq=()=>new Request('https://fixture.invalid/run',{method:'POST',headers:{authorization:'Bearer fixture-internal','content-type':'application/json'},body:JSON.stringify({kind:'bridge',op:'profile',arg:profiles[0].profile_id,owner:scopeOwner,epoch:cfg.epoch,cut_id:cfg.cut_id})});
 let unusedReads=0;
 const unused={prepare(){unusedReads++;throw Error('unused role queried');}};
 try{
  // A bad required identity is rejected with no source calls, even when
  // the unused Bir role is inaccessible.
  const badAds={prepare(sql){if(sql.includes('overlay_identity'))return {bind:()=>({sql:"SELECT 'bad' AS role,'bad' AS cut_id,'bad' AS schema_digest",params:[]})};return bindings.ads.prepare(sql);},batch:xs=>bindings.ads.batch(xs)};
  const startRequests=intercepted.kufar;
  const denied=await child(cfg,meta).fetch(scopeReq(),{...workerEnv,BIR_DELTA:unused,ADS_DELTA:badAds});
  assert.equal((await denied.json()).ok,false);
  assert.equal(intercepted.kufar,startRequests);
  assert.equal(unusedReads,0);
  // A full actual saved-data profile operation uses only its required roles.
  const allowed=await child(cfg,meta).fetch(scopeReq(),{...workerEnv,BIR_DELTA:unused});
  const result=await allowed.json();assert(result.ok,JSON.stringify(result));
  assert.equal(unusedReads,0);
  console.log('STAGE29_SCOPED_CHILD '+JSON.stringify({required_identity_checked:true,unused_role_reads:unusedReads,profile_succeeded:true,calls:result.usage.calls,production_writes:0}));
 }finally{physical.shared.prepare('DELETE FROM cutover_owners WHERE run_id=?').run(scopeOwner);}
 const workerChild=child(cfg,meta);let invoked=0,maxChild=0;
 workerEnv.NATIVE_CHILD={fetch:async req=>{
  invoked++;const v=await workerChild.fetch(req,workerEnv),copy=v.clone();
  const data=await copy.json();maxChild=Math.max(maxChild,data.usage?.calls||0);return v;
 }};
 const bridgeParent=parent('bridge',cfg,meta);
 assert.deepEqual(await (await bridgeParent.fetch(new Request('https://fixture.invalid/health'),{})).json(),{ok:true,service:'kufar-bir-bridge',profileCoverage:'v7-census-plus-market',native:true});
 assert.deepEqual(await (await parent('bir',cfg,meta).fetch(new Request('https://fixture.invalid/health'),{})).json(),{ok:true,service:'bir-history-residential',project:'Minsk World',native:true});
 assert.equal((await bridgeParent.fetch(new Request('https://fixture.invalid/scan',{method:'POST'}),workerEnv)).status,401);
 clock=Math.floor((clock+24*3600000)/900000)*900000+120000;
 let work;
 const event={cron:'2,17,32,47 * * * *',scheduledTime:clock};
 await bridgeParent.scheduled(event,workerEnv,{waitUntil(p){work=p;}});const bridgeResult=await work;
 assert(bridgeResult.ok&&bridgeResult.selectedProfiles===25&&bridgeResult.market);
 const completedCalls=invoked;
 await bridgeParent.scheduled(event,workerEnv,{waitUntil(p){work=p;}});const duplicate=await work;
 assert(duplicate.skipped&&invoked===completedCalls);
 const birParent=parent('bir',cfg,meta);
 const beforeBir=invoked;
 const response=await birParent.fetch(new Request('https://fixture.invalid/scan',{method:'POST',headers:{authorization:'Bearer fixture-bir'}}),workerEnv);
 const birResult=await response.json();assert(response.ok&&birResult.ok&&birResult.parsed===1049&&invoked===beforeBir+1);
 assert.equal(physical.shared.prepare('SELECT COUNT(*) AS n FROM cutover_owners').get().n,0);
 assert.equal(physical.shared.prepare("SELECT state FROM stage29_tick_runs WHERE kind='bridge' AND slot=?").get(new Date(event.scheduledTime).toISOString().replace(/\.000Z$/,'+00:00')).state,'completed');
 assert(maxChild<=40&&completedCalls<=31);
 console.log('STAGE29_NATIVE_SCHEDULER '+JSON.stringify({full_stress_profiles:25,full_stress_proposals:100,full_stress_child_calls:31,excess_capacity_rejected_before_fetch:true,actual_profiles:bridgeResult.selectedProfiles,actual_market:true,actual_bir_rows:birResult.parsed,duplicate_tick_skipped:true,synchronous_http_preserved:true,max_child_d1_calls:maxChild,owners_after:0,real_service_binding_deployed:false,production_writes:0}));
 for(const r of roles)assert.equal(physical[r].prepare('PRAGMA integrity_check').get().integrity_check,'ok');
 assert.equal(base.prepare('SELECT price_eur FROM kufar_ads_live WHERE ad_id=?').get(id).price_eur,prior.price_eur);
 console.log('STAGE29_NATIVE_CORE '+JSON.stringify({bir:birMetrics,profiles:runs.length,profile_max_calls:Math.max(...runs.map(r=>r.calls)),profile_total_calls:runs.reduce((a,r)=>a+r.calls,0),profile_source_requests:sourceCalls,market:marketMetrics,one_proposal_calls:budget.calls,original_guard_preserved:true,atomic_seed_rollback:true,baseline_unchanged:true,per_child_budget:40,actual_worker_cpu_verified:false,production_writes:0}));
}finally{console.warn=warns;source.close();base.close();for(const d of Object.values(physical))d.close();globalThis.Date=RealDate;globalThis.setTimeout=realTimeout;}
