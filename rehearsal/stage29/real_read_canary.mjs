// Real D1 read-only bounded comparison against existing inactive destinations.
// No source fetch, data copy, D1 mutation, Telegram or production deployment.
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import {NativeOverlay,NativeBudget} from './native_overlay.mjs';
const IDS={baseline:['d8dd0219-8070-4f48-980d-312eba26209e','bir-minsk-world-history'],bir:['71c386de-efd6-4d8b-a1c0-08aedd275075','bir-overlay-bir'],ads:['1e77ace2-bb10-4c7c-bd6d-8f6445a696c3','bir-overlay-ads'],bridge:['47808f63-27b8-408a-87c0-fbd1fbdb9174','bir-overlay-bridge'],shared:['80e578af-9715-4d4a-9bad-b5495338b480','bir-overlay-shared']};
const account=process.env.CF_ACCOUNT_ID,token=process.env.CF_D1_API_TOKEN;
assert(process.env.STAGE29_READONLY_CANARY==='1'&&/^[a-f0-9]{32}$/.test(account)&&token);
const headers={Authorization:'Bearer '+token,'Content-Type':'application/json'};
const limit=25000,usage={reads:0,writes:0,requests:0},byRole={};
async function call(role,stmts){
 const [id,name]=IDS[role];
 assert(usage.reads<limit,'Bounded canary allowance reached');
 if(stmts)assert(stmts.length>=1&&stmts.length<=100&&stmts.every(s=>/^SELECT\b/i.test(s.sql)&&!s.sql.includes(';')&&s.params.length<=100),'Only explicit SELECT permitted');
 const root='https://api.cloudflare.com/client/v4/accounts/'+account+'/d1/database/'+id;
 const response=await fetch(root+(stmts?'/query':''),{method:stmts?'POST':'GET',headers,...(stmts?{body:JSON.stringify(stmts.length===1?stmts[0]:{batch:stmts})}:{})});
 if(!response.ok)throw Error('D1 HTTP '+response.status);
 const body=await response.json();assert(body.success,'D1 request rejected');
 if(!stmts){assert(body.result.uuid===id&&body.result.name===name,'Wrong database');return;}
 assert(body.result.length===stmts.length&&body.result.every(x=>x.success!==false),'Failed read batch');
 usage.requests++;
 const m=byRole[role]??={reads:0,writes:0,requests:0};m.requests++;
 for(const x of body.result){
  const read=x.meta?.rows_read,write=x.meta?.rows_written;
  assert(Number.isInteger(read)&&read>=0&&write===0&&!x.meta?.changed_db,'Read-only result not confirmed');
  usage.reads+=read;m.reads+=read;
 }
 assert(usage.reads<=limit,'Canary read allowance exceeded');
 return body.result;
}
const sql=(role,s,p=[])=>call(role,[{sql:s,params:p}]).then(r=>r[0].results);
function binding(role){
 return {prepare(sql){const stmt={sql,params:[]};return {stmt,bind(...params){return {stmt:{sql,params}};}};},batch(items){return call(role,items.map(x=>x.stmt));}};
}
const digest=rows=>createHash('sha256').update(JSON.stringify(rows.map(r=>JSON.stringify(Object.fromEntries(Object.entries(r).sort(([a],[b])=>a.localeCompare(b))))).sort())).digest('hex');
const snapshot=()=>({...usage});
const diff=(a,b)=>Object.fromEntries(Object.keys(a).map(k=>[k,b[k]-a[k]]));
for(const r of Object.keys(IDS))await call(r);
async function inactive(){
 const g=await sql('shared','SELECT mode,epoch,closed FROM cutover_control WHERE id=1');
 assert.deepEqual(g,[{mode:'legacy',epoch:0,closed:1}]);
 for(const role of ['bir','ads','bridge','shared']){
  assert.deepEqual(await sql(role,'SELECT COUNT(*) AS n FROM overlay_identity'),[{n:0}]);
  assert.deepEqual(await sql(role,'SELECT rev FROM overlay_revision WHERE id=1'),[{rev:0}]);
 }
 assert.deepEqual(await sql('shared','SELECT COUNT(*) AS n FROM cutover_owners'),[{n:0}]);
}
await inactive();
const meta={bir_objects:{role:'bir',base:true,pk:['id']},bir_scans:{role:'bir',base:true,pk:['scan_id']},kufar_ads_live:{role:'ads',base:true,pk:['ad_id']},kufar_profiles:{role:'bridge',base:true,pk:['profile_id']},kufar_bridge_state:{role:'bridge',base:true,pk:['profile_id']}};
const budget=new NativeBudget(40),db={};
for(const role of ['bir','ads','bridge'])db[role]=new NativeOverlay(binding('baseline'),binding(role),meta,role,budget);
const results={};
async function compare(label,role,query,params=[]){
 const start=snapshot(),a=await sql('baseline',query,params),old=diff(start,snapshot());
 const before=snapshot(),calls=budget.calls;
 const b=await db[role].query(query,params),over=diff(before,snapshot()),used=budget.calls-calls;
 const control=await sql('baseline',query,params),stable=digest(a)===digest(control);
 if(stable)assert.equal(digest(a),digest(b),'Changed results: '+label);
 results[label]={stable,matched:stable?true:null,rows:a.length,legacy_reads:old.reads,overlay_reads:over.reads,overlay_calls:used};
 return stable?a:null;
}
await compare('bir_latest','bir',"SELECT checked_at FROM bir_scans WHERE status='ok' ORDER BY checked_at DESC LIMIT 1");
await compare('bir_active','bir',"SELECT id,house,listing_json,detail_json,detail_fetched_at FROM bir_objects WHERE present=1");
const profiles=await compare('profile_schedule','bridge',"SELECT p.profile_id,s.last_success_at FROM kufar_profiles p LEFT JOIN kufar_bridge_state s ON s.profile_id=p.profile_id WHERE p.enabled=1 AND p.source='v7_census' ORDER BY p.profile_id");
assert(profiles&&profiles.length>=1&&profiles.length<=25,'Census changed or larger than verified native capacity');
let chosen=null;
for(const {profile_id} of profiles.slice(0,5)){
 const n=(await sql('baseline','SELECT COUNT(*) AS n FROM kufar_ads_live WHERE profile_id=? AND present=1',[profile_id]))[0].n;
 if(n>0&&n<=400){chosen=profile_id;break;}
}
if(!chosen)throw Error('No bounded sample profile');
const active=await compare('profile_ads','ads',"SELECT ad_id,profile_id,url,price_eur,price_byn,area,rooms,floor,address,title,list_time,raw_json FROM kufar_ads_live WHERE profile_id=? AND present=1",[chosen]);
if(active){
 const keys=active.slice(0,75).map(x=>x.ad_id);
 await compare('ad_primary_keys','ads','SELECT ad_id,profile_id,price_eur,price_byn,area,rooms,floor,address,title,present,raw_json FROM kufar_ads_live WHERE ad_id IN ('+keys.map(()=>'?').join(',')+')',keys);
}
await inactive();
const stable=Object.values(results).filter(x=>x.stable);
assert(stable.length>=3&&stable.every(x=>x.matched),'Not enough stable comparisons');
console.log('STAGE29_REAL_READ_CANARY '+JSON.stringify({results,actual_d1_metrics:usage,by_role:byRole,compared_stable:stable.length,baseline_still_mutable:true,empty_delta_only:true,worker_cpu_verified:false,full_day_billed_usage_verified:false,all_destinations_inactive:true,production_writes:0}));
