// Real native Worker canary, only synthetic fixtures and explicitly bound
// scratch databases. No live sites, no production data, no scheduled trigger.
import {NativeOverlay,NativeBudget} from './native_overlay.mjs';
function check(ok,msg){if(!ok)throw Error(msg);}
const meta={kufar_ads_live:{role:'ads',base:true,cols:['ad_id','profile_id','present','price_eur','raw_json'],pk:['ad_id'],seq:null},kufar_bridge_events:{role:'ads',base:true,cols:['event_id','ad_id','observed_at','event_type'],pk:['event_id'],seq:50}};
export default {async fetch(req,env){
 if(req.method!=='POST'||!env.CANARY_TOKEN||req.headers.get('authorization')!=='Bearer '+env.CANARY_TOKEN)return new Response('Not found',{status:404});
 const budget=new NativeBudget(40),d=new NativeOverlay(env.BASELINE,env.ADS,meta,'ads',budget);
 const profile="SELECT ad_id,raw_json,price_eur FROM kufar_ads_live WHERE profile_id=? AND present=1";
 try{
  let a=await d.prepare(profile).bind('profile').all();
  check(a.results.length===45,'Expected 45 fixture ads');
  const before=await d.prepare('SELECT price_eur FROM kufar_ads_live WHERE ad_id=?').bind('fixture-0').first();
  check(before.price_eur===100,'Canary already mutated');
  await d.batch([d.prepare('UPDATE kufar_ads_live SET price_eur=? WHERE ad_id=?').bind(95,'fixture-0'),d.prepare('INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type) VALUES(?,?,?)').bind('fixture-0','2026-12-12T00:15:00Z','field_changed')]);
  const after=await d.prepare('SELECT price_eur FROM kufar_ads_live WHERE ad_id=?').bind('fixture-0').first();
  check(after.price_eur===95,'Wrong overlay price');
  await d.prepare('DELETE FROM kufar_ads_live WHERE ad_id=?').bind('fixture-1').run();
  a=await d.prepare(profile).bind('profile').all();
  check(a.results.length===44&&!a.results.some(r=>r.ad_id==='fixture-1'),'Baseline deletion resurrected');
  const ev=await d.prepare('SELECT event_id FROM kufar_bridge_events WHERE ad_id=?').bind('fixture-0').all();
  check(ev.results.map(r=>r.event_id).sort((a,b)=>a-b).join(',')==='50,51','Wrong event sequence');
  return Response.json({ok:true,fixture_rows:45,active_after:44,event_sequence_preserved:true,calls:budget.calls,rows_read:budget.reads,rows_written:budget.writes,production_writes:0});
 }catch(e){return Response.json({ok:false,error:String(e),calls:budget.calls},{status:500});}
}};
