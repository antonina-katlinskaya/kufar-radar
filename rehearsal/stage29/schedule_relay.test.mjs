import assert from 'node:assert/strict';
import {worker,tick} from './schedule_relay.mjs';
let requests=[];
const fake=async(url,options)=>{requests.push({url,method:options.method,body:JSON.parse(options.body)});return new Response(null,{status:204});};
const env={STAGE29_RELAY_ENABLED:'1',GITHUB_DISPATCH_TOKEN:'fixture-token',BIR_SCAN_TOKEN:'fixture-bir',BRIDGE_SCAN_TOKEN:'fixture-bridge'};
const start=Date.parse('2026-12-12T00:00:00Z');
for(const [kind,offset,cron] of [['bir',0,'*/15 * * * *'],['bridge',2,'2,17,32,47 * * * *']]){
 const w=worker(kind,fake);let promises=[];
 for(let i=0;i<96;i++){
  const t=start+(i*15+offset)*60000;
  assert.equal(tick(kind,t),new Date(t).toISOString());
  await w.scheduled({cron,scheduledTime:t},env,{waitUntil(p){promises.push(p);}});
 }
 const results=await Promise.all(promises);
 assert(results.every(x=>x.accepted===true&&x.completed===false));
 assert.equal((await w.fetch(new Request('https://fixture.invalid/health'),{})).status,200);
 assert.equal((await w.fetch(new Request('https://fixture.invalid/scan',{method:'POST'}),env)).status,401);
 const token=kind==='bir'?'fixture-bir':'fixture-bridge';
 const req=new Request('https://fixture.invalid/scan',{method:'POST',headers:{authorization:'Bearer '+token}});
 assert.equal((await w.fetch(req,env)).status,503);
 const authorized=await w.fetch(req,{...env,STAGE29_HTTP_RELAY_ENABLED:'1'});
 assert.equal(authorized.status,202);assert.equal((await authorized.json()).completed,false);
 await assert.rejects(w.scheduled({cron:'* * * * *',scheduledTime:start},env,{waitUntil(){}}));
 assert.throws(()=>tick(kind,start+(offset+1)*60000));
}
const scheduled=requests.filter(r=>r.body.inputs.source==='cloudflare-cron');
assert.equal(scheduled.length,192);
assert.equal(new Set(scheduled.map(r=>r.body.inputs.kind+':'+r.body.inputs.scheduled_at)).size,192);
assert(scheduled.every(r=>r.url.endsWith('/stage29-collector-dispatch.yml/dispatches')&&r.body.ref==='main'));
const failure=worker('bir',async()=>new Response(null,{status:429}));
const bad=await failure.fetch(new Request('https://fixture.invalid/scan',{method:'POST',headers:{authorization:'Bearer fixture-bir'}}),{...env,STAGE29_HTTP_RELAY_ENABLED:'1'});
assert.equal(bad.status,503);
console.log('STAGE29_RELAY '+JSON.stringify({bir_ticks:96,bridge_ticks:96,all_unique_scheduled_slots:192,auth_preserved:true,async_acceptance_not_completion:true,rejection_detected:true,real_dispatches:0,production_deployment:false}));
