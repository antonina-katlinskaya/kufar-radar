// Independent native execution candidate. Parent uses original schedule and
// synchronous HTTP semantics; each bounded child uses a separate invocation.
// No default configuration, public child endpoint or production deployment.
import {NativeBudget,nativeBindings} from './native_overlay.mjs';
import {scan as birScan} from '../stage24/bir.mjs';
import {scanProfile,scanMarket,drainNative,profileDue,profileIntervalMinutes} from '../stage24/bridge.mjs';
import {tick} from './schedule_relay.mjs';
const ROLES=['bir','ads','bridge','shared'];
const CRON={bir:'*/15 * * * *',bridge:'2,17,32,47 * * * *'};
const AUTH={bir:'BIR_SCAN_TOKEN',bridge:'BRIDGE_SCAN_TOKEN'};
const S=(sql,params=[])=>({sql,params});
const usage=b=>({calls:b.calls,reads:b.reads,writes:b.writes});
const normSlot=s=>s?.replace(/\.000Z$/,'+00:00')??null;
function validate(cfg){
 if(!cfg||cfg.version!==1||!Number.isInteger(cfg.epoch)||cfg.epoch<1||
    !/^[a-zA-Z0-9._-]{1,128}$/.test(cfg.cut_id)||!/^[a-f0-9]{64}$/.test(cfg.schema_digest))throw Error('Explicit native configuration required');
}
function physical(env){
 const roles={bir:env.BIR_DELTA,ads:env.ADS_DELTA,bridge:env.BRIDGE_DELTA,shared:env.SHARED_DELTA};
 if(!env.BASELINE||ROLES.some(r=>!roles[r]))throw Error('Missing native physical role');
 return roles;
}
export async function verify(cfg,env,budget,meta,required=ROLES){
 const roles=physical(env);
 const [base]=await budget.batch(env.BASELINE,[S('SELECT cut_id FROM stage29_baseline_seal WHERE id=1')]);
 if(base.length!==1||base[0].cut_id!==cfg.cut_id)throw Error('Wrong native baseline cut');
 for(const role of required){
  const tables=Object.entries(meta).filter(([,m])=>m.role===role).map(([name])=>name);
  if(tables.some(t=>!Array.isArray(meta[t].triggers)))throw Error('Missing native guard manifest');
  const trial=cfg.cut_id.startsWith('trial-');
  const meter=trial?cfg.trialSchema?.[role]:[];
  if(!Array.isArray(meter)||(trial&&!meter.length))throw Error('Missing trial limits');
  const expected=[...tables.flatMap(t=>meta[t].triggers),...meter].sort();
  const items=[S('SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1')];
  const extra=trial?" OR name GLOB 'stage29_bound_*' OR name='stage29_window'":"";
  if(tables.length)items.push(S("SELECT sql FROM sqlite_schema WHERE (type='trigger' AND tbl_name IN ("+tables.map(()=>'?').join(',')+"))"+extra,tables));
  const [rows,guards=[]]=await budget.batch(roles[role],items);
  const v=rows[0];if(rows.length!==1||v.role!==role||v.cut_id!==cfg.cut_id||v.schema_digest!==cfg.schema_digest)throw Error('Wrong native role identity');
  if(JSON.stringify(guards.map(r=>r.sql).sort())!==JSON.stringify(expected))throw Error('Missing or changed native SQL guards: '+role);
 }
 return Object.fromEntries(required.map(role=>[role,roles[role]]));
}
class Admission{
 constructor(db,cfg,budget){this.db=db;this.cfg=cfg;this.budget=budget;this.owner=null;this.slot=null;}
 call(items){return this.budget.batch(this.db,items);}
 async enter(kind,slot){
  this.slot=normSlot(slot);this.kind=kind;
  const [state,ledger]=await this.call([S('SELECT mode,epoch,closed FROM cutover_control WHERE id=1'),S('SELECT state FROM stage29_tick_runs WHERE kind=? AND slot=?',[kind,this.slot])]);
  if(state.length!==1||state[0].mode!=='overlay'||state[0].epoch!==this.cfg.epoch||state[0].closed)throw Error('Native gate unavailable');
  if(this.slot&&ledger[0]?.state==='completed')return false;
  if(this.slot&&ledger.length&&ledger[0].state!=='failed')throw Error('Unconfirmed scheduled tick');
  const owner=kind+':native:'+crypto.randomUUID();
  const items=[S('INSERT INTO cutover_owners(run_id,epoch,mode) VALUES(?,?,?)',[owner,this.cfg.epoch,'overlay'])];
  if(this.slot)items.push(S("INSERT INTO stage29_tick_runs(kind,slot,state,run_id) VALUES(?,?,'running',?) ON CONFLICT(kind,slot) DO UPDATE SET state='running',run_id=excluded.run_id WHERE stage29_tick_runs.state='failed'",[kind,this.slot,owner]));
  // If acknowledgement is lost, the durable owner remains. Do not retry
  // automatically or run a second producer until the outcome is reconciled.
  await this.call(items);this.owner=owner;
  if(this.slot){
   const [r]=await this.call([S('SELECT state,run_id FROM stage29_tick_runs WHERE kind=? AND slot=?',[kind,this.slot])]);
   if(r.length!==1||r[0].state!=='running'||r[0].run_id!==owner)throw Error('Native slot claim not confirmed');
  }
  return true;
 }
 async finish(success){
  if(!this.owner||this.budget.uncertainWrite)throw Error('Native owner not safe to release');
  const items=[];
  if(this.slot)items.push(S("UPDATE stage29_tick_runs SET state=? WHERE kind=? AND slot=? AND run_id=? AND state='running'",[success?'completed':'failed',this.kind,this.slot,this.owner]));
  items.push(S("DELETE FROM cutover_owners WHERE run_id=? AND epoch=? AND mode='overlay'",[this.owner,this.cfg.epoch]));
  await this.call(items);
  const [owners,ledger]=await this.call([S('SELECT run_id FROM cutover_owners WHERE run_id=?',[this.owner]),S('SELECT state,run_id FROM stage29_tick_runs WHERE kind=? AND slot=?',[this.kind,this.slot])]);
  if(owners.length||this.slot&&(ledger.length!==1||ledger[0].state!==(success?'completed':'failed')||ledger[0].run_id!==this.owner))throw Error('Native completion not confirmed');
  this.owner=null;
 }
}
export async function planBridge(profiles,invoke,now=Date.now()){
 const selected=profiles.filter(p=>profileDue(p.profile_id,p.last_success_at,now)).sort((a,b)=>profileIntervalMinutes(a.profile_id)-profileIntervalMinutes(b.profile_id)||a.profile_id.localeCompare(b.profile_id));
 // Cloudflare permits 32 invocations in a service-binding chain. Parent +
 // every selected profile + market + up to five 20-job drain batches.
 // Do not truncate a profile list or silently reduce the original drain cap.
 if(selected.length+7>32)throw Error('Native service-chain capacity exceeded; full scan not started');
 let calls=0;
 const run=async(op,arg)=>{calls++;if(calls>31)throw Error('Service-chain cap');return invoke(op,arg);};
 const results=[],failures=[];
 for(const p of selected){
  const v=await run('profile',p.profile_id);
  if(v.ok)results.push(v.result);else failures.push({profile:p.profile_id,error:v.error});
 }
 const market=await run('market');
 if(!market.ok)failures.push({profile:'market',error:market.error});
 let processed=0,limitReached=false,proposalRecovery={ok:true,processed:0,limitReached:false};
 for(let i=0;i<5;i++){
  const d=await run('drain');
  if(!d.ok){proposalRecovery={ok:false,error:d.error,processed};break;}
  processed+=d.result.processed;limitReached=d.result.limitReached;
  proposalRecovery={ok:true,processed,limitReached};
  if(!limitReached)break;
 }
 return {ok:failures.length===0&&proposalRecovery.ok,profilesTotal:profiles.length,selectedProfiles:selected.length,results,failures,market:market.ok?market.result:null,proposalRecovery,nativeChildCalls:calls};
}
// Preserve the deployed Bir backup schedule. Manual scans always run.
export async function recentBir(base,delta,budget,now=Date.now()){
 const sql="SELECT checked_at FROM bir_scans WHERE status='ok' ORDER BY checked_at DESC LIMIT 1";
 const [origin]=await budget.batch(base,[S(sql)]);
 const [changes]=await budget.batch(delta,[S(sql)]);
 const last=[origin[0]?.checked_at,changes[0]?.checked_at].filter(Boolean).sort().at(-1);
 const age=now-Date.parse(last||'');
 return Number.isFinite(age)&&age>=0&&age<30*60*1000;
}
export function parent(kind,cfg,meta){
 validate(cfg);if(!CRON[kind])throw Error('Unknown parent');
 async function execute(env,slot){
  if(env.STAGE29_NATIVE_ENABLED!=='1'||!env.NATIVE_CHILD||!env.NATIVE_INTERNAL_TOKEN)throw Error('Native execution disabled');
  const budget=new NativeBudget(40),roles=await verify(cfg,env,budget,meta),gate=new Admission(roles.shared,cfg,budget);
  if(!await gate.enter(kind,slot))return {ok:true,skipped:true,reason:'duplicate_scheduled_tick'};
  let uncertain=false;
  async function invoke(op,arg){
   try{
    const reply=await env.NATIVE_CHILD.fetch(new Request('https://native-child.invalid/run',{method:'POST',headers:{authorization:'Bearer '+env.NATIVE_INTERNAL_TOKEN,'content-type':'application/json'},body:JSON.stringify({kind,op,arg,owner:gate.owner,epoch:cfg.epoch,cut_id:cfg.cut_id})}));
    if(!reply.ok)throw Error('Native child transport failure');
    const v=await reply.json();
    if(typeof v.ok!=='boolean'||typeof v.uncertain!=='boolean'||v.uncertain)throw Error('Unconfirmed native child outcome');
    return v;
   }catch(e){uncertain=true;throw e;}
  }
  try{
   let result;
   if(kind==='bir'){
    if(slot && await recentBir(env.BASELINE,roles.bir,budget)){
     result={ok:true,skipped:true,reason:'recent_success'};
    }else{
     const v=await invoke('bir');
     result=v.ok?v.result:{ok:false,error:v.error};
    }
   }else{
    const db=nativeBindings(env.BASELINE,roles,meta,budget).BRIDGE_DB;
    const profiles=(await db.prepare("SELECT p.profile_id,s.last_success_at FROM kufar_profiles p LEFT JOIN kufar_bridge_state s ON s.profile_id=p.profile_id WHERE p.enabled=1 AND p.source='v7_census' ORDER BY p.profile_id").all()).results;
    result=await planBridge(profiles,invoke);
   }
   await gate.finish(result.ok===true);
   return {...result,parentUsage:usage(budget)};
  }catch(e){
   // A local planning error or clean source failure can release only after
   // all awaited children settled. Ambiguous child/D1 writes retain owner.
   if(!uncertain&&!budget.uncertainWrite&&gate.owner)try{await gate.finish(false);}catch{}
   throw e;
  }
 }
 return {
  async fetch(req,env){
   const path=new URL(req.url).pathname;
   if(path==='/health')return Response.json(kind==='bir'?{ok:true,service:'bir-history-residential',project:'Minsk World',native:true}:{ok:true,service:'kufar-bir-bridge',profileCoverage:'v7-census-plus-market',native:true});
   if(path!=='/scan'||req.method!=='POST')return new Response('Not found',{status:404});
   if(!env[AUTH[kind]]||req.headers.get('authorization')!=='Bearer '+env[AUTH[kind]])return new Response('Unauthorized',{status:401});
   try{return Response.json(await execute(env,null));}catch(e){return Response.json({ok:false,error:String(e)},{status:503});}
  },
  async scheduled(event,env,ctx){
   if(event.cron!==CRON[kind])throw Error('Unexpected cron');
   ctx.waitUntil(execute(env,tick(kind,event.scheduledTime)));
  }
 };
}
export function child(cfg,meta){
 validate(cfg);
 return {async fetch(req,env){
  if(env.STAGE29_NATIVE_ENABLED!=='1'||req.method!=='POST'||!env.NATIVE_INTERNAL_TOKEN||req.headers.get('authorization')!=='Bearer '+env.NATIVE_INTERNAL_TOKEN)return new Response('Not found',{status:404});
  const budget=new NativeBudget(40);
  try{
   const job=await req.json();
   if(job.cut_id!==cfg.cut_id||job.epoch!==cfg.epoch||!['bir','bridge'].includes(job.kind)||typeof job.owner!=='string'||!job.owner.startsWith(job.kind+':native:'))throw Error('Invalid child request');
   // Verify exactly the physical roles this operation is allowed to access.
   // Parent admission still verifies every role; children independently
   // verify the baseline and all roles they actually use.
   const required=job.kind==='bir'&&job.op==='bir'?['bir','shared']:
     job.kind==='bridge'&&(job.op==='profile'||job.op==='market')?['ads','bridge','shared']:
     job.kind==='bridge'&&job.op==='drain'?['bir','ads','bridge','shared']:null;
   if(!required)throw Error('Unsupported native child operation');
   const roles=await verify(cfg,env,budget,meta,required);
   const [owner]=await budget.batch(roles.shared,[S("SELECT o.run_id FROM cutover_owners o JOIN cutover_control c ON c.id=1 WHERE o.run_id=? AND o.epoch=? AND o.mode='overlay' AND c.mode='overlay' AND c.epoch=o.epoch",[job.owner,cfg.epoch])]);
   if(owner.length!==1)throw Error('Native child not admitted');
   const allBindings=nativeBindings(env.BASELINE,roles,meta,budget);
   const bindings={STAGE29_NATIVE_BATCH_DETAILS:true};
   for(const role of required)bindings[role.toUpperCase()+'_DB']=allBindings[role.toUpperCase()+'_DB'];
   let result;
   if(job.kind==='bir'&&job.op==='bir')result=await birScan(bindings);
   else if(job.kind==='bridge'&&job.op==='profile'&&/^[0-9]{1,20}$/.test(job.arg))result=await scanProfile(bindings,job.arg);
   else if(job.kind==='bridge'&&job.op==='market')result=await scanMarket(bindings);
   else if(job.kind==='bridge'&&job.op==='drain')result=await drainNative(bindings,20);
   else throw Error('Unsupported native child operation');
   return Response.json({ok:result?.ok!==false,result,uncertain:budget.uncertainWrite,usage:usage(budget)});
  }catch(e){return Response.json({ok:false,error:String(e),uncertain:budget.uncertainWrite,usage:usage(budget)});}
 }};
}
