// Actual scheduled collector entry points using explicit stage29 RPC.
// No default database IDs, no fallback to the old monolith.
import {writeFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
import {startRpc} from '../stage28/overlay_node.mjs';
import {scan as birScan,refreshAllDetails} from '../stage24/bir.mjs';
import {scan as bridgeScan} from '../stage24/bridge.mjs';
export async function collect(rpc,kind,options={},workers={birScan,refreshAllDetails,bridgeScan}){
 const admission=await rpc.call({op:'admission'});
 if(!admission?.admitted){
  if(!admission?.duplicate_tick)throw Error('Collector admission refused');
  return {result:{ok:true,skipped:true,reason:'duplicate_scheduled_tick'},usage:await rpc.call({op:'metrics'})};
 }
 const env={BIR_DB:rpc.binding('bir'),ADS_DB:rpc.binding('ads'),BRIDGE_DB:rpc.binding('bridge'),SHARED_DB:rpc.binding('shared')};
 let result;
 if(kind==='bridge'){
  result=await workers.bridgeScan(env,options.group??null,options.priority??[]);
  if(!result.ok)throw Error('Bridge scan incomplete; owner retained');
 }else if(kind==='bir'||kind==='nightly'){
  const fresh=Number(options.freshMinutes??0);
  let checkedAt;
  if(kind==='bir'&&Number.isFinite(fresh)&&fresh>0){
   const latest=await env.BIR_DB.prepare("SELECT checked_at FROM bir_scans WHERE status='ok' ORDER BY checked_at DESC LIMIT 1").first();
   const age=Date.now()-Date.parse(latest?.checked_at||'');
   if(Number.isFinite(age)&&age>=0&&age<=fresh*60000){
    result={ok:true,skipped:true,reason:'fresh_snapshot',checked_at:latest.checked_at,age_seconds:Math.round(age/1000)};
    checkedAt=latest.checked_at;
   }
  }
  if(!result){
   result=await workers.birScan(env);
   if(!result.ok)throw Error('Bir scan incomplete; owner retained');
   const latest=await env.BIR_DB.prepare("SELECT checked_at FROM bir_scans WHERE status='ok' ORDER BY checked_at DESC LIMIT 1").first();
   checkedAt=latest?.checked_at;
   if(!checkedAt)throw Error('Successful Bir scan metadata missing');
  }
  if(options.exportMetaPath)writeFileSync(options.exportMetaPath,JSON.stringify({ok:true,checked_at:checkedAt}));
  if(kind==='nightly'){
   const details=await workers.refreshAllDetails(env);
   if(!details.ok)throw Error('Bir detail refresh incomplete; owner retained');
   result={...result,details};
  }
 }else throw Error('Unknown collector');
 const usage=await rpc.call({op:'metrics'});
 const finish=await rpc.call({op:'finish'});
 if(!finish?.released)throw Error('Gate release not confirmed');
 return {result,usage};
}
async function main(){
 const kind=process.argv[2],config=process.env.STAGE29_RUNTIME_CONFIG;
 if(!config||!['bir','bridge','nightly'].includes(kind))throw Error('Explicit runtime configuration and collector kind required');
 const rpc=startRpc(['-m','rehearsal.stage29.remote_rpc',config,kind]);
 try{
  const result=await collect(rpc,kind,{freshMinutes:process.env.BIR_SKIP_IF_FRESH_MINUTES,exportMetaPath:process.env.BIR_EXPORT_META_PATH,
   group:['0','1'].includes(process.env.KUFAR_GROUP)?Number(process.env.KUFAR_GROUP):null,
   priority:(process.env.KUFAR_PRIORITY_PROFILES||'').split(',').map(s=>s.trim()).filter(Boolean)});
  console.log(JSON.stringify(result));
 }catch(error){
  // Ordinary source failure can release after confirmed writes; an ambiguous
  // D1 mutation cannot. Preserve original failure exit either way.
  try{await rpc.call({op:'abort'});}catch{console.error('Unconfirmed cutover owner retained');}
  throw error;
 }finally{await rpc.close();}
}
if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href)await main();
