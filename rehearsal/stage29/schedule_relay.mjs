// Candidate relay for existing Cloudflare schedules. No D1 writes, no
// source fetch, no production deployment. GitHub acceptance is NOT a scan
// success. The live synchronous /scan callers must be audited before use.
const REPO='antonina-katlinskaya/kufar-radar';
const CRON={bir:'*/15 * * * *',bridge:'2,17,32,47 * * * *'};
const SERVICE={bir:'bir-history-residential',bridge:'kufar-bir-bridge'};
const AUTH={bir:'BIR_SCAN_TOKEN',bridge:'BRIDGE_SCAN_TOKEN'};
export function tick(kind,scheduledTime){
 if(!Object.hasOwn(CRON,kind)||!Number.isSafeInteger(scheduledTime))throw Error('Invalid scheduled tick');
 const d=new Date(scheduledTime),minute=d.getUTCMinutes();
 if(minute%15!==(kind==='bir'?0:2)||d.getUTCSeconds()!==0||d.getUTCMilliseconds()!==0)throw Error('Unexpected scheduled minute');
 return d.toISOString();
}
export async function dispatch(kind,scheduledAt,env,request=fetch){
 if(!Object.hasOwn(CRON,kind)||env.STAGE29_RELAY_ENABLED!=='1'||!env.GITHUB_DISPATCH_TOKEN)throw Error('Relay disabled or not configured');
 if(scheduledAt!==null)tick(kind,Date.parse(scheduledAt));
 const response=await request('https://api.github.com/repos/'+REPO+'/actions/workflows/stage29-collector-dispatch.yml/dispatches',{
  method:'POST',
  headers:{Authorization:'Bearer '+env.GITHUB_DISPATCH_TOKEN,'Content-Type':'application/json','Accept':'application/vnd.github+json','User-Agent':'KufarRadar-stage29-relay'},
  body:JSON.stringify({ref:'main',inputs:{kind,scheduled_at:scheduledAt||'',source:scheduledAt?'cloudflare-cron':'authenticated-http'}})
 });
 if(response.status!==204&&response.status!==200)throw Error('GitHub dispatch rejected: HTTP '+response.status);
 return {accepted:true,completed:false,kind,scheduled_at:scheduledAt};
}
export function worker(kind,request=fetch){
 if(!Object.hasOwn(CRON,kind))throw Error('Invalid relay kind');
 return {
  async scheduled(event,env,ctx){
   if(event.cron!==CRON[kind])throw Error('Unexpected cron configuration');
   ctx.waitUntil(dispatch(kind,tick(kind,event.scheduledTime),env,request));
  },
  async fetch(req,env){
   const path=new URL(req.url).pathname;
   if(path==='/health')return Response.json({ok:true,service:SERVICE[kind],execution:'github-dispatch',scan_completed:false});
   if(path!=='/scan'||req.method!=='POST')return new Response('Not found',{status:404});
   if(!env[AUTH[kind]]||req.headers.get('authorization')!=='Bearer '+env[AUTH[kind]])return new Response('Unauthorized',{status:401});
   // Do not silently substitute async acceptance for the legacy synchronous
   // endpoint. Enable this only after every caller understands HTTP 202.
   if(env.STAGE29_HTTP_RELAY_ENABLED!=='1')return Response.json({ok:false,error:'Asynchronous HTTP relay not authorized'},{status:503});
   try{return Response.json(await dispatch(kind,null,env,request),{status:202});}
   catch(e){return Response.json({ok:false,error:String(e)},{status:503});}
  }
 };
}
