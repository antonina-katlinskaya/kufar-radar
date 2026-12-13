// Real REST transport, synthetic fixture IDs only; no source fetch.
import assert from 'node:assert/strict';
import {startRpc} from '../stage28/overlay_node.mjs';
import {collect} from './collector_entry.mjs';
import {drain} from '../stage24/bridge.mjs';
const config=process.argv[2];assert(config);
const rpc=startRpc(['-m','rehearsal.stage29.remote_rpc',config,'bridge']);
const aid='stage29-fixture-ad',bid='stage29-fixture-bir',stamp='2026-12-12T12:01:00Z';
globalThis.fetch=()=>{throw Error('Live site access forbidden');};
try{
 const result=await collect(rpc,'bridge',{},{
  bridgeScan:async env=>{
   const old=await env.ADS_DB.prepare('SELECT price_eur FROM kufar_ads_live WHERE ad_id=?').bind(aid).first();
   assert.equal(old.price_eur,100000);
   const payload={id:aid,area:40,rooms:1,floor:2,address:'fixture',raw_json:'{"category":"1010"}'};
   await env.ADS_DB.batch([
    env.ADS_DB.prepare('UPDATE kufar_ads_live SET price_eur=?,observed_at=? WHERE ad_id=?').bind(99000,stamp,aid),
    env.ADS_DB.prepare('INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)').bind(aid,stamp,'field_changed','price_eur','100000','99000','fixture-update'),
    env.ADS_DB.prepare('INSERT INTO pending_proposals(ad_id,version,payload) VALUES(?,?,?)').bind(aid,stamp,JSON.stringify(payload))]);
   assert.equal((await drain(env)).processed,1);
   await env.BIR_DB.prepare('UPDATE bir_objects SET present=0 WHERE id=?').bind(bid).run();
   await env.SHARED_DB.prepare("INSERT INTO service_state(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at").bind('fixture-state','updated',stamp).run();
   return {ok:true};
  }
 });
 assert(result.result.ok);
 console.log('STAGE29_REMOTE_NODE '+JSON.stringify({collector_entrypoint:true,actual_proposal_drain:true,synthetic_only:true,usage:result.usage,production_writes:0}));
}finally{await rpc.close();}
