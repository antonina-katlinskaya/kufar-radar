// Real scratch D1 native/Python/native handoff. No live source.
import {NativeOverlay,NativeBudget} from './native_overlay.mjs';
const meta={kufar_ads_live:{role:'ads',base:true,cols:['ad_id','profile_id','observed_at','list_time','price_eur','price_byn','area','rooms','floor','address','title','url','raw_json','first_seen','last_seen','present'],pk:['ad_id'],seq:null},kufar_bridge_events:{role:'ads',base:true,cols:['event_id','ad_id','observed_at','event_type','field','old_value','new_value','scan_id'],pk:['event_id'],seq:100}};
function check(ok,msg){if(!ok)throw Error(msg);}
export default {async fetch(req,env){
 if(req.method!=='POST'||!env.CANARY_TOKEN||req.headers.get('authorization')!=='Bearer '+env.CANARY_TOKEN)return new Response('Not found',{status:404});
 const path=new URL(req.url).pathname;
 if(!['/native1','/native2'].includes(path))return new Response('Not found',{status:404});
 const first=path==='/native1',old=first?100000:98000,next=first?99000:97000;
 const budget=new NativeBudget(40),d=new NativeOverlay(env.BASELINE,env.ADS,meta,'ads',budget),id='fixture-0';
 try{
  const prev=await d.prepare('SELECT price_eur,price_byn FROM kufar_ads_live WHERE ad_id=?').bind(id).first();
  check(prev.price_eur===old&&prev.price_byn===300000,'Incorrect previous state');
  const stamp=first?'2026-12-12T00:01:00Z':'2026-12-12T00:03:00Z';
  await d.batch([d.prepare('UPDATE kufar_ads_live SET price_eur=?,observed_at=? WHERE ad_id=?').bind(next,stamp,id),
   d.prepare('INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)').bind(id,stamp,'field_changed','price_eur',String(old),String(next),first?'native-one':'native-two')]);
  const before=budget.calls,after=await d.prepare('SELECT price_eur FROM kufar_ads_live WHERE ad_id=?').bind(id).first();
  check(after.price_eur===next&&budget.calls-before===1,'Delta-only lookup did not use one batch');
  await d.prepare('UPDATE kufar_ads_live SET price_byn=? WHERE ad_id=?').bind(300100,id).run();
  check((await d.prepare('SELECT price_byn FROM kufar_ads_live WHERE ad_id=?').bind(id).first()).price_byn===300000,'Original FX guard failed');
  const rows=(await d.prepare('SELECT event_id FROM kufar_bridge_events WHERE ad_id=?').bind(id).all()).results.map(r=>r.event_id).sort((a,b)=>a-b);
  check(rows.join(',')===(first?'100,101':'100,101,102,103'),'Event sequence differs');
  return Response.json({ok:true,phase:path,price:next,events:rows,delta_lookup_calls:1,calls:budget.calls,rows_read:budget.reads,rows_written:budget.writes,production_writes:0});
 }catch(e){return Response.json({ok:false,error:String(e),calls:budget.calls},{status:500});}
}};
