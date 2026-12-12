// Real restored schema, actual candidate workers, simulated source responses.
// Only disposable SQLite paths are accepted; every fetch is intercepted.
import assert from 'node:assert/strict';
import {startOverlay} from './overlay_node.mjs';
import {join} from 'node:path';
import {scan as birScan,refreshAllDetails,parseRows} from '../stage24/bir.mjs';
import {scanProfile,scanMarket,drain,propose} from '../stage24/bridge.mjs';
const root=process.argv[2];
assert(root&&process.argv[3],'missing disposable fixture path or clock');
assert(!process.env.CF_D1_API_TOKEN,'production credential present');
// The preceding notification rehearsal advanced selected copies to daytime.
let clock=Date.parse(process.argv[3])+24*3600000;
const RealDate=Date,realTimeout=setTimeout;
globalThis.Date=class extends RealDate{constructor(...a){super(...(a.length?a:[clock]));}static now(){return clock;}};
globalThis.setTimeout=(fn,_ms,...args)=>realTimeout(fn,0,...args);
let fault=null;
const rpc=startOverlay(root,process.argv[4]);
const opened={};
for(const role of ['bir','ads','bridge','shared'])opened[role]=rpc.binding(role,(r,i)=>fault?.(r,i));
const env={BIR_DB:opened.bir,ADS_DB:opened.ads,BRIDGE_DB:opened.bridge,SHARED_DB:opened.shared};
async function rows(role,q,...p){return opened[role].read(q,p);}
async function one(role,q,...p){return (await rows(role,q,...p))[0];}
async function write(role,q,...p){return opened[role].write([{owner:role,sql:q,args:p}]);}
async function seq(role,table){return (await one(role,'SELECT seq FROM sqlite_sequence WHERE name=?',table))?.seq??0;}
function tick(){clock+=61*60000;}
const stock=await rows('bir','SELECT id,house,listing_json,detail_json FROM bir_objects WHERE present=1 ORDER BY id');
assert(stock.length>100,'expected actual residential inventory');
const inventory=new Map();
const details=new Map();
for(const r of stock){
 const listing=JSON.parse(r.listing_json),detail=JSON.parse(r.detail_json);
 assert(typeof listing.raw_html==='string','missing source HTML');
 assert(detail.id===r.id&&detail.object==='Minsk World','invalid stored detail identity');
 inventory.set(r.id,listing.raw_html);details.set(r.id,detail);
}
assert(parseRows([...inventory.values()].join('')).length===stock.length,'incomplete real inventory fixture');
const target=stock.find(r=>Number.isFinite(Number(details.get(r.id).Rassrochka10_cena))&&Number(details.get(r.id).Rassrochka10_cena)>100);
assert(target,'no real price fixture');
let profileFeed=[],marketFeed=[];
let intercepted={bir:0,kufar:0};
globalThis.fetch=async (input,opts={})=>{
 const u=new URL(String(input));
 if(u.hostname==='birby.by'){
  intercepted.bir++;
  const p=new URLSearchParams(opts.body);
  if(u.pathname.endsWith('get-number-of-objects-for-pc/'))return new Response(String(inventory.size));
  if(u.pathname.endsWith('get-search-objects-in-building/')){
   const values=[...inventory.values()];if(p.get('ascdesc')==='DESC')values.reverse();
   return new Response(values.join(''));
  }
  if(u.pathname.endsWith('get-object-by-tablerow-click/')){
   const detail=details.get(p.get('objectid'));assert(detail,'unknown local detail fixture');
   return new Response(JSON.stringify(detail));
  }
 }
 if(u.hostname==='cre-api.kufar.by'){
  intercepted.kufar++;
  const data=u.searchParams.has('atid')?profileFeed:marketFeed;
  return {ok:true,json:async()=>({ads:data,total:data.length,pagination:{pages:[]}})};
 }
 throw Error('unexpected network URL rejected');
};
const previousWarn=console.warn;console.warn=()=>{};
try{
 const beforeBir=await seq('bir','bir_events'),beforeAds=await seq('ads','kufar_bridge_events');
 const html=inventory.get(target.id);
 const parsed=parseRows(html)[0];
 assert(parsed.prices_eur.length>0,'missing fixture EUR price');
 const span=/<span\b[^>]*\btprice\b[^>]*>[\s\S]*?<\/span>/i;
 assert(span.test(html),'missing EUR span');
 inventory.set(target.id,html.replace(span,x=>x.slice(0,x.indexOf('>')+1)+String(parsed.prices_eur[0]+123)+' €</span>'));
 tick();
 const br=await birScan(env);assert(br.ok&&br.parsed===stock.length,'actual Bir inventory scan failed');
 assert((await one('bir',"SELECT COUNT(*) n FROM bir_events WHERE event_id>? AND object_id=? AND event_type='field_changed' AND field='prices_eur'",beforeBir,target.id)).n===1,'catalog EUR history missing or duplicated');
 const beforePrice=await seq('bir','bir_events');
 const price=Number(details.get(target.id).Rassrochka10_cena)+100;
 details.set(target.id,{...details.get(target.id),Rassrochka10_cena:price});
 let injected=false;
 fault=(role,item)=>{if(!injected&&role==='bir'&&item.sql.startsWith('INSERT INTO bir_events')&&item.args[0]===target.id&&item.args[3]==='Rassrochka10_cena'){injected=true;return true;}return false;};
 tick();
 const sweep=await refreshAllDetails(env);fault=null;
 assert(injected&&sweep.ok&&sweep.details===stock.length,'full detail recovery failed '+JSON.stringify({injected,ok:sweep.ok,details:sweep.details,expected:stock.length,fresh:sweep.activeFresh,errors:sweep.errors.length}));
 assert((await one('bir',"SELECT COUNT(*) n FROM bir_events WHERE event_id>? AND object_id=? AND field='Rassrochka10_cena'",beforePrice,target.id)).n===1,'detail price history missing or duplicated');
 assert(Number((await one('bir',"SELECT json_extract(detail_json,'$.Rassrochka10_cena') price FROM bir_objects WHERE id=?",target.id)).price)===price,'detail price not recovered');
 const addressMap={'Дом 4.2':'Николы Теслы ул, 33, Минск','Дом 11.1':'Игоря Лученка ул, 18, Минск','Дом 11.2':'Игоря Лученка ул, 22, Минск','Дом 11.5':'Михаила Савицкого ул, 25, Минск','Дом 16.39':'Михаила Савицкого ул, 24, Минск','Дом 18.1':'Белградская ул, 1, Минск','Дом 21.1':'Брилевская ул, 54, Минск','Дом 22.7':'проспект Мира, 8, Минск','Дом 27.5':'Леонида Левина ул, 3, Минск','Дом 27.6':'Игоря Лученка ул, 4, Минск','Дом 27.11.1':'Михаила Савицкого ул, 9, Минск'};
 const base=stock.find(r=>{const d=details.get(r.id);return addressMap[r.house]&&[d.comnat,d.etaj,d.obschPloschad].every(x=>Number.isFinite(Number(x))&&Number(x)>0);});
 assert(base,'no supported actual house fixture');
 const d=details.get(base.id),pid='999999999925',account='999999999926',ids=['99999999992501','99999999992502','99999999992503'];
 assert(!(await one('bridge','SELECT 1 n FROM kufar_profiles WHERE profile_id=?',pid)),'fixture profile collides');
 assert(!(await one('ads','SELECT 1 n FROM kufar_ads_live WHERE ad_id IN (?,?,?)',...ids)),'fixture ad collides');
 await write('bridge',"INSERT INTO kufar_profiles(profile_id,account_id,company,contact_names,source,enabled,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?)",pid,account,'test','test','v7_census',1,new Date().toISOString(),new Date().toISOString());
 function ad(id,eur=100000,category='1010',byn=300000,floor=Number(d.etaj)){
  return {ad_id:id,account_id:account,company_ad:true,category,subject:'Минск Мир',ad_parameters:[{p:'category',v:category,vl:category==='1010'?'Квартиры':'Коммерческая недвижимость'},{p:'size',v:Number(d.obschPloschad)},{p:'rooms',v:Number(d.comnat)},{p:'floor',v:floor}],account_parameters:[{p:'address',v:addressMap[base.house]}],calculator:[{currency:'EUR',price:eur*100},{currency:'BYN',price:byn*100}],list_time:'2026-12-01T10:00:00Z'};
 }
 const profile=async()=>{tick();await scanProfile(env,pid);await drain(env);};
 const market=async()=>{tick();await scanMarket(env);await drain(env);};
 profileFeed=[ad(ids[0]),ad(ids[1])];marketFeed=[ad(ids[2])];
 await profile();await market();
 assert((await one('ads',"SELECT COUNT(*) n FROM kufar_bridge_events WHERE event_id>? AND ad_id IN (?,?,?) AND event_type='appeared'",beforeAds,...ids)).n===3,'appearance history missing');
 assert((await one('bridge','SELECT COUNT(*) n FROM kufar_match_proposals WHERE ad_id IN (?,?,?)',...ids)).n===3,'missing initial projections');
 profileFeed=[ad(ids[0],100000,'1050',301000),ad(ids[1])];
 await profile();
 assert((await one('ads',"SELECT CAST(json_extract(raw_json,'$.category') AS TEXT) category FROM kufar_ads_live WHERE ad_id=?",ids[0])).category==='1050','category update suppressed by FX guard');
 assert(!(await one('bridge','SELECT 1 n FROM kufar_match_proposals WHERE ad_id=?',ids[0])),'stale commercial projection');
 const invalidVersion=(await one('bridge','SELECT version FROM proposal_applied_versions WHERE ad_id=?',ids[0])).version;
 profileFeed=[ad(ids[0]),ad(ids[1]),ad(ids[2])];await profile();
 assert((await one('bridge','SELECT 1 n FROM kufar_match_proposals WHERE ad_id=?',ids[0])),'eligible proposal not restored');
 await propose(env.BIR_DB,env.BRIDGE_DB,{id:ids[0],area:40,rooms:1,floor:2,address:'test',raw_json:'{"category":"1050"}'},invalidVersion);
 assert((await one('bridge','SELECT 1 n FROM kufar_match_proposals WHERE ad_id=?',ids[0])),'obsolete invalidation removed current proposal');
 assert((await one('ads','SELECT profile_id FROM kufar_ads_live WHERE ad_id=?',ids[2])).profile_id===pid,'verified owner not restored');
 profileFeed=[ad(ids[0]),ad(ids[1])];await profile();await profile();
 assert((await one('ads','SELECT present FROM kufar_ads_live WHERE ad_id=?',ids[2])).present===0,'confirmed disappearance not recorded');
 await market();
 assert((await one('ads','SELECT present FROM kufar_ads_live WHERE ad_id=?',ids[2])).present===1,'market return not recorded');
 assert((await one('ads',"SELECT COUNT(*) n FROM kufar_bridge_events WHERE event_id>? AND ad_id=? AND event_type='returned'",beforeAds,ids[2])).n===1,'market return missing or duplicated');
 marketFeed=[ad(ids[2],100100)];await market();
 assert((await one('ads',"SELECT COUNT(*) n FROM kufar_bridge_events WHERE event_id>? AND ad_id=? AND field='price_eur'",beforeAds,ids[2])).n===1,'market price event missing or duplicated');
 assert((await one('ads','SELECT COUNT(*) n FROM pending_proposals')).n===0,'pending proposals not drained');
 for(const role of Object.keys(opened))assert((await one(role,'PRAGMA integrity_check')).integrity_check==='ok','integrity failure');
 console.log('STAGE28_OVERLAY_COLLECTORS '+JSON.stringify({bir_inventory:br.parsed,bir_full_detail_refresh:sweep.details,detail_fault_recovered:injected,catalog_price_event:1,detail_price_event:1,kufar_fixture_ads:3,commercial_invalidation:true,old_replay_rejected:true,market_return:true,market_price_change:true,remaining_queue:0,source_responses_simulated:intercepted,production_writes:0}));
 console.log('STAGE28_OVERLAY_IO '+JSON.stringify(await rpc.call({op:'metrics'})));
}finally{console.warn=previousWarn;await rpc.close();globalThis.Date=RealDate;globalThis.setTimeout=realTimeout;}
