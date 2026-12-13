// Scheduled runner integration with saved real data, never live source sites.
import assert from 'node:assert/strict';
import {gunzipSync} from 'node:zlib';
import {createHash} from 'node:crypto';
import {join} from 'node:path';
import {readFileSync} from 'node:fs';
import {startRpc} from '../stage28/overlay_node.mjs';
import {collect} from './collector_entry.mjs';
import {parseRows} from '../stage24/bir.mjs';
const root=process.argv[2];assert(root&&!process.env.CF_D1_API_TOKEN&&!process.env.CF_ACCOUNT_ID);
const RealDate=Date,realTimeout=setTimeout;let clock=Date.now();
globalThis.Date=class extends RealDate{constructor(...a){super(...(a.length?a:[clock]));}static now(){return clock;}};
globalThis.setTimeout=(fn,_ms,...args)=>realTimeout(fn,0,...args);
const rpcFor=kind=>startRpc(['-m','rehearsal.stage29.runtime_fixture','serve',root,kind]);
const query=(rpc,role,sql,params=[])=>rpc.call({op:'query',role,sql,params});
const makeRaw=row=>{
 let raw=JSON.parse(row.raw_json);
 if(raw._radar_raw_ref)throw Error('Unexpected active archive reference');
 if(raw._radar_raw_v===1){
  const bytes=gunzipSync(Buffer.from(raw._radar_raw_gzip,'base64'));
  assert.equal(createHash('sha256').update(bytes).digest('hex'),raw._radar_raw_sha256);
  raw=JSON.parse(bytes.toString('utf8'));
 }
 assert.equal(String(raw.ad_id),String(row.ad_id));return raw;
};
let intercepted={bir:0,kufar:0},inventory=new Map(),details=new Map(),feeds=new Map(),market=[],initialCursor=new Map();
function feedPage(arr,token,key){
 let page=0;
 if(token){
  if(token.startsWith('fixture:'))page=Number(token.split(':')[1]);
  else if(token===initialCursor.get(key)?.cursor)page=Math.max(1,(initialCursor.get(key)?.page_number||2)-1);
  else throw Error('Unrecognized fixture cursor');
 }
 assert(Number.isInteger(page)&&page>=0);
 const start=page*45,next=start+45<arr.length?'fixture:'+(page+1):null;
 return {ads:arr.slice(start,start+45),total:arr.length,pagination:{pages:next?[{label:'next',token:next}]:[]}};
}
globalThis.fetch=async (input,opts={})=>{
 const u=new URL(String(input));
 if(u.hostname==='birby.by'){
  intercepted.bir++;
  const p=new URLSearchParams(opts.body);
  if(u.pathname.endsWith('get-number-of-objects-for-pc/'))return new Response(String(inventory.size));
  if(u.pathname.endsWith('get-search-objects-in-building/')){
   const rows=[...inventory.values()];if(p.get('ascdesc')==='DESC')rows.reverse();
   return new Response(rows.join(''));
  }
  if(u.pathname.endsWith('get-object-by-tablerow-click/')){
   const d=details.get(p.get('objectid'));assert(d,'Missing detail fixture');return new Response(JSON.stringify(d));
  }
 }
 if(u.hostname==='cre-api.kufar.by'){
  intercepted.kufar++;
  const p=u.searchParams.get('atid')||'market';
  assert(p==='market'||feeds.has(p),'Unknown profile fixture');
  return new Response(JSON.stringify(feedPage(p==='market'?market:feeds.get(p),u.searchParams.get('cursor'),p)));
 }
 throw Error('External source access forbidden');
};
let rpc=rpcFor('bir');
try{
 const latest=(await query(rpc,'bir',"SELECT checked_at FROM bir_scans WHERE status='ok' ORDER BY checked_at DESC LIMIT 1"))[0];
 clock=Date.parse(latest.checked_at)+60000;
 const stock=await query(rpc,'bir','SELECT id,listing_json,detail_json FROM bir_objects WHERE present=1');
 for(const row of stock){inventory.set(row.id,JSON.parse(row.listing_json).raw_html);details.set(row.id,JSON.parse(row.detail_json));}
 assert.equal(stock.length,1049);assert.equal(parseRows([...inventory.values()].join('')).length,stock.length);
 const skip=await collect(rpc,'bir',{freshMinutes:10,exportMetaPath:join(root,'meta.json')});
 assert(skip.result.skipped&&intercepted.bir===0);
 assert.equal(JSON.parse(readFileSync(join(root,'meta.json'))).checked_at,latest.checked_at);
}finally{await rpc.close();}
clock+=60*60000;rpc=rpcFor('nightly');
let nightly;
try{
 nightly=await collect(rpc,'nightly',{exportMetaPath:join(root,'meta.json')});
 assert(nightly.result.ok&&nightly.result.details.ok);
 assert.equal(nightly.result.details.details,inventory.size);
 assert.equal(nightly.result.details.activeFresh,inventory.size);
}finally{await rpc.close();}
clock+=24*3600000;rpc=rpcFor('bridge');
let bridge;
const beforeWarn=console.warn;console.warn=()=>{};
try{
 const profiles=await query(rpc,'bridge',"SELECT profile_id FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id");
 assert.equal(profiles.length,25);
 const states=await query(rpc,'bridge','SELECT profile_id,cursor,page_number FROM kufar_bridge_state');
 for(const row of states)initialCursor.set(String(row.profile_id),row);
 let total=0;
 for(const {profile_id} of profiles){
  const rows=await query(rpc,'ads','SELECT ad_id,raw_json,list_time FROM kufar_ads_live WHERE profile_id=? AND present=1 ORDER BY list_time DESC,ad_id',[profile_id]);
  const feed=rows.map(makeRaw);
  feeds.set(String(profile_id),feed);total+=feed.length;
 }
 assert.equal(total,5917);
 // At most six realistic market pages; these are saved company ads, not a
 // reconstruction of the entire market at the original timestamp.
 market=[...feeds.values()].flat().filter(a=>a.company_ad).slice(0,270);
 assert(market.length>=135,'Insufficient realistic market fixture');
 bridge=await collect(rpc,'bridge');
 assert(bridge.result.ok&&bridge.result.profilesTotal===25&&bridge.result.selectedProfiles===25);
 assert(bridge.result.market&&bridge.result.market.fetched>=135);
 assert(bridge.result.failures.length===0);
 console.log('STAGE29_ENTRYPOINTS '+JSON.stringify({fresh_skip:true,nightly_cards:nightly.result.details.details,profiles:bridge.result.selectedProfiles,fixture_active_ads:total,market_fixture_ads:market.length,market_fetched:bridge.result.market.fetched,source_requests:intercepted,nightly_local_usage:nightly.usage,bridge_local_usage:bridge.usage,production_writes:0}));
}finally{console.warn=beforeWarn;await rpc.close();globalThis.Date=RealDate;globalThis.setTimeout=realTimeout;}
