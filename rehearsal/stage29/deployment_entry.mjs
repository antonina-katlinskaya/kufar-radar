// Inactive installation entry. The full native implementation is bundled,
// but neither an HTTP request nor a scheduled event can touch D1 until
// the explicit activation flag and exact final manifest are supplied.
// Do not give the new deployment the existing production worker's routes.
import {parent,child} from './native_schedule.mjs';
function runtime(env){
 if(env.STAGE29_NATIVE_ENABLED!=='1')return null;
 const kind=env.STAGE29_NATIVE_KIND;
 if(!['bir','bridge','child'].includes(kind))throw Error('Explicit native role required');
 if(!env.STAGE29_NATIVE_CONFIG||!env.STAGE29_NATIVE_META||!env.NATIVE_INTERNAL_TOKEN)throw Error('Missing final native manifest or credentials');
 const cfg=JSON.parse(env.STAGE29_NATIVE_CONFIG),meta=JSON.parse(env.STAGE29_NATIVE_META);
 if(!meta||Object.keys(meta).length<10)throw Error('Incomplete final native metadata');
 return kind==='child'?child(cfg,meta):parent(kind,cfg,meta);
}
export default {
 async fetch(req,env,ctx){
  if(env.STAGE29_NATIVE_ENABLED!=='1')return Response.json({ok:false,active:false},{status:503});
  try{return await runtime(env).fetch(req,env,ctx);}catch(e){return Response.json({ok:false,error:'Native configuration or admission unavailable'},{status:503});}
 },
 async scheduled(event,env,ctx){
  const app=runtime(env);
  if(!app)return;
  if(typeof app.scheduled!=='function')throw Error('Child cannot own a schedule');
  return app.scheduled(event,env,ctx);
 }
};
