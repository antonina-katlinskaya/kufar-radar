// Candidate pre-cutover protection for the native Cloudflare Workers.
// No production deployment. Existing handler authentication and cron are
// preserved. A failed/uncertain run keeps its owner for explicit reconciliation.
export async function runGated(env,mode,operation,{scope,runId}={}){
 if(!['bir','bridge'].includes(scope))throw Error('Explicit legacy collector scope required');
 runId=runId??scope+':legacy:'+crypto.randomUUID();
 if(!runId.startsWith(scope+':legacy:')||runId.length>200)throw Error('Invalid legacy owner identity');
 const db=env.CUTOVER_GATE_DB;
 if(!db)throw Error('Cutover coordinator missing; refusing work');
 const state=await db.prepare("SELECT mode,epoch,closed FROM cutover_control WHERE id=1").first();
 if(!state||state.closed||state.mode!==mode||!Number.isInteger(state.epoch))throw Error('Cutover admission refused');
 // SQL trigger rechecks the mode and epoch in the same transaction. The read
 // above is not sufficient by itself; a concurrent closure must reject entry.
 const inserted=await db.prepare("INSERT INTO cutover_owners(run_id,epoch,mode) VALUES(?,?,?)").bind(runId,state.epoch,mode).run();
 if(inserted?.success===false)throw Error('Cutover admission failed');
 const result=await operation();
 // Never claim a failed source run is safe to switch past automatically.
 if(result?.ok!==true)throw Error('Unconfirmed operation; coordinator owner retained');
 const released=await db.prepare("DELETE FROM cutover_owners WHERE run_id=? AND epoch=? AND mode=?").bind(runId,state.epoch,mode).run();
 if(released?.success===false)throw Error('Cutover release failed');
 return result;
}
export function legacyWorker(original,scan,tokenName,{group=false,scope}={}){
 if(!['bir','bridge'].includes(scope))throw Error('Explicit legacy collector scope required');
 return {
  async fetch(request,env,ctx){
   const u=new URL(request.url);
   // Health, unsupported routes and unauthorized requests keep precisely
   // the original handler behavior, with no coordinator read/write.
   if(u.pathname!=='/scan'||request.method!=='POST'||!env[tokenName]||
      request.headers.get('authorization')!==('Bearer '+env[tokenName]))
    return original.fetch(request,env,ctx);
   const g=u.searchParams.get('group');
   try{return Response.json(await runGated(env,'legacy',()=>group?scan(env,g==='0'||g==='1'?Number(g):null):scan(env),{scope}));}
   catch(e){return Response.json({ok:false,error:String(e)},{status:503});}
  },
  async scheduled(_event,env,ctx){
   ctx.waitUntil(runGated(env,'legacy',()=>scan(env),{scope}));
  }
 };
}
