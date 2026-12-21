import {lookupPackedAds} from './packed-ads-archive.mjs';
import {loadProfileArchiveIndex,loadProfileArchiveIndexes,updateProfileArchiveIndex} from './packed-ads-profile-index.mjs';
// Lossless storage envelope. Keep only the year/category projection used by
// the bridge; Python readers restore the complete original bytes and verify SHA.
export async function packRaw(raw) {
  const obj=JSON.parse(raw);
  if(!obj||typeof obj!=='object'||Array.isArray(obj))throw Error('Invalid raw listing');
  if(obj._radar_raw_v===1)return raw;
  const bytes=new TextEncoder().encode(raw);
  const zipped=new Uint8Array(await new Response(new Blob([bytes]).stream().pipeThrough(new CompressionStream('gzip'))).arrayBuffer());
  const digest=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),b=>b.toString(16).padStart(2,'0')).join('');
  let binary='';for(let i=0;i<zipped.length;i++)binary+=String.fromCharCode(zipped[i]);
  const envelope={_radar_raw_v:1,_radar_raw_gzip:btoa(binary),_radar_raw_sha256:digest};
  if(Object.hasOwn(obj,'category'))envelope.category=obj.category;
  for(const k of ['account_id','account_parameters'])if(Object.hasOwn(obj,k))envelope[k]=obj[k];
  if(Object.hasOwn(obj,'ad_parameters'))envelope.ad_parameters=(obj.ad_parameters||[]).filter(x=>x&&['category','year_built'].includes(x.p));
  const result=JSON.stringify(envelope);
  return new TextEncoder().encode(result).length<bytes.length?result:raw;
}
const API='https://cre-api.kufar.by/ads-search/v1/engine/v2/search/rendered-paginated';
const MARKET_PAGES=3;
const storedYear = "raw_json";

async function mergePackedAds(db, ids, previous, enabled, profileIndexes = new Map()) {
  if (enabled !== '1') return profileIndexes;
  const missing = [...new Set(ids.map(String))].filter(id => !previous.has(id));
  const archived = missing.length ? await lookupPackedAds(db, missing) : new Map();
  const neededProfiles = [...new Set([...archived.values()].map(row => String(row.profile_id))) ]
    .filter(profile => profile && !profileIndexes.has(profile));
  const extraIndexes = await loadProfileArchiveIndexes(db, neededProfiles);
  for (const [profile, index] of extraIndexes) profileIndexes.set(profile, index);
  for (const [id, row] of archived) {
    if (profileIndexes.get(String(row.profile_id))?.inactiveIds.has(String(id))) row.present = 0;
    previous.set(id, row);
  }
  const requested = new Set(ids.map(String));
  for (const index of profileIndexes.values()) {
    for (const id of index.activeIds) {
      if (requested.has(id) && !previous.has(id)) throw new Error('Packed profile index references missing archived ad: '+id);
    }
    for (const id of index.inactiveIds) {
      if (requested.has(id) && !previous.has(id)) throw new Error('Packed profile index references missing inactive archived ad: '+id);
    }
  }
  return profileIndexes;
}

function restorePackedAd(db, old, patch = {}) {
  const row = {...old, ...patch};
  return db.prepare('INSERT INTO kufar_ads_live(rowid,ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)')
    .bind(row.rowid,row.ad_id,row.profile_id,row.observed_at,row.list_time,row.price_eur,row.price_byn,row.area,row.rooms,row.floor,row.address,row.title,row.url,row.raw_json,row.first_seen,row.last_seen,row.present);
}
function yearBuilt(raw) {
  const value=param(raw?.ad_parameters,'year_built');
  return value==null ? null : String(value);
}
function addYearDifference(old,row,diffs) {
  old.year_built=yearBuilt(JSON.parse(old.raw_json));
  row.year_built=yearBuilt(JSON.parse(row.raw_json));
  if(old.year_built!==row.year_built)diffs.push('year_built');
}

// Spend two extra deep pages only on the affected Alyona Dovgun profile.
// All other profile/page limits and the existing request pacing stay unchanged.
export function deepPageBudget(profile) {
  return String(profile)==='11093294'?4:2;
}
// A numeric profile is authoritative only when the ad is observed in its
// verified profile feed (scanProfile is called for enabled v7_census rows).
// Never infer ownership from account_id or overwrite a different numeric profile.
export function shouldRepairVerifiedOwner(previousProfile, observedProfile) {
  return /^\d+$/.test(String(observedProfile)) &&
    typeof previousProfile==='string' && previousProfile.startsWith('account:');
}
// Raw account IDs in the market feed are not stable public profile identifiers.
export function marketDiscoveryProfile(accountId) {
  return `account:${accountId}`;
}
const HOUSE_ADDRESS={
 'Дом 4.2':'Николы Теслы ул, 33, Минск','Дом 11.1':'Игоря Лученка ул, 18, Минск','Дом 11.2':'Игоря Лученка ул, 22, Минск',
 'Дом 11.5':'Михаила Савицкого ул, 25, Минск','Дом 16.39':'Михаила Савицкого ул, 24, Минск','Дом 18.1':'Белградская ул, 1, Минск',
 'Дом 21.1':'Брилевская ул, 54, Минск','Дом 22.7':'проспект Мира, 8, Минск',
 'Дом 24.2.1':'площадь Старый Аэропорт, 2, Минск','Дом 24.2.2':'площадь Старый Аэропорт, 2, Минск',
 'Дом 24.2.3':'площадь Старый Аэропорт, 2, Минск','Дом 24.2.4':'площадь Старый Аэропорт, 2, Минск',
 'Дом 24.2.5':'площадь Старый Аэропорт, 2, Минск','Дом 27.5':'Леонида Левина ул, 3, Минск',
 'Дом 27.6':'Игоря Лученка ул, 4, Минск','Дом 27.11.1':'Михаила Савицкого ул, 9, Минск'
};
function param(rows,key) {const p=(rows||[]).find(x=>x?.p===key);return Array.isArray(p?.v)?p.v[0]:p?.v??null;}
function label(rows,key) {const p=(rows||[]).find(x=>x?.p===key);return Array.isArray(p?.vl)?p.vl[0]:p?.vl??null;}
function num(v) {const n=Number(v);return v==null||v===''||!Number.isFinite(n)?null:n;}
function price(ad,currency) {const p=(ad.calculator||[]).find(x=>x.currency===currency);return p?.price!=null?Number(p.price)/100:null;}
function claimed(ad) {const p=ad.ad_parameters||[];const s=[label(p,'re_district'),label(p,'new_buildings_apartment_complex'),ad.subject].join(' ').toLowerCase();return /минск[ -]мир|minsk world/.test(s);}
function parsed(ad,profile) {const p=ad.ad_parameters||[],account=ad.account_parameters||[];return {id:String(ad.ad_id),profile,price_eur:price(ad,'EUR'),price_byn:price(ad,'BYN'),area:num(param(p,'size')),rooms:num(param(p,'rooms')),floor:num(param(p,'floor')),address:param(account,'address'),title:ad.subject||null,url:ad.ad_link||`https://re.kufar.by/vi/${ad.ad_id}`,list_time:ad.list_time||null,raw_json:JSON.stringify(ad)};}
/* Pause between Kufar requests so pages are not fetched in a burst. */
const KUFAR_PAUSE_MS=2000;let lastKufarAt=0;
async function pace() {const wait=lastKufarAt+KUFAR_PAUSE_MS-Date.now();if(wait>0)await new Promise(r=>setTimeout(r,wait));lastKufarAt=Date.now();}
async function fetchPage(profile,cursor) {await pace();const u=new URL(API);for(const [k,v] of Object.entries({atid:profile,lang:'ru',size:'45',typ:'sell',prn:'1000',sort:'lst.d'}))u.searchParams.set(k,v);if(cursor)u.searchParams.set('cursor',cursor);const r=await fetch(u.toString(),{headers:{'User-Agent':'Mozilla/5.0'}});if(!r.ok){if(r.status===403){const body=(await r.text()).slice(0,300);console.error('Kufar access denied',{profile,status:r.status,contentType:r.headers.get('content-type'),cfRay:r.headers.get('cf-ray'),body});}throw Error(`Kufar ${profile}: HTTP ${r.status}`);}const d=await r.json();if(!Array.isArray(d.ads))throw Error('Kufar ads missing');const next=(d.pagination?.pages||[]).find(x=>x.label==='next')?.token||null;return {ads:d.ads,next,total:Number(d.total)||null};}
async function fetchMarket(cursor) {await pace();const u=new URL(API);for(const [k,v] of Object.entries({cat:'1010',red:'170',cmp:'1',lang:'ru',size:'45',typ:'sell',sort:'lst.d'}))u.searchParams.set(k,v);if(cursor)u.searchParams.set('cursor',cursor);const r=await fetch(u.toString(),{headers:{'User-Agent':'Mozilla/5.0'}});if(!r.ok)throw Error(`Kufar market: HTTP ${r.status}`);const d=await r.json();if(!Array.isArray(d.ads))throw Error('Kufar market ads missing');return {ads:d.ads,next:(d.pagination?.pages||[]).find(x=>x.label==='next')?.token||null,total:Number(d.total)||null};}
async function batches(db,statements) {for(let i=0;i<statements.length;i+=35)await db.batch(statements.slice(i,i+35));}
async function ensureSchema(db) {
 await db.prepare("CREATE TABLE IF NOT EXISTS kufar_bridge_seen_state(profile_id TEXT PRIMARY KEY,seen_ids_json TEXT NOT NULL,pending_missing_json TEXT NOT NULL)").run();
}
function event(db,id,now,scanId,type,field=null,oldValue=null,newValue=null) {return db.prepare('INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)').bind(id,now,type,field,oldValue,newValue,scanId);}
const addressTokens=s=>String(s||'').toLowerCase().replaceAll('ё','е').match(/[а-яa-z0-9]+/g)?.filter(x=>!['минск','ул','улица','дом','д','площадь','пл','проспект','пр'].includes(x))||[];
function addressMatch(a,b) {const aa=addressTokens(a),bb=addressTokens(b),nums=new Set(aa.filter(x=>/\d/.test(x)));return !!(nums.size && bb.some(x=>nums.has(x)) && aa.some(x=>bb.includes(x)&&!/\d/.test(x)));}
async function propose(db,r,now) {
 if(r.area==null||r.rooms==null||r.floor==null)return;
 const raw=JSON.parse(r.raw_json);
 if(String(raw.category)==='1050'||String(param(raw.ad_parameters,'category'))==='1050')return;
 const query=await db.prepare("SELECT id,house,CAST(json_extract(detail_json,'$.obschPloschad') AS REAL) AS area FROM bir_objects WHERE present=1 AND json_extract(detail_json,'$.comnat')=? AND json_extract(detail_json,'$.etaj')=? AND CAST(json_extract(detail_json,'$.obschPloschad') AS REAL) BETWEEN ? AND ?").bind(r.rooms,r.floor,r.area-0.11,r.area+0.11).all();
 const candidates=query.results.filter(x=>Number(x.area)===r.area || Math.round((Number(x.area)+1e-9)*10)/10===r.area);
 const addressed=candidates.filter(x=>addressMatch(r.address,HOUSE_ADDRESS[x.house]));
 let level='NO_MATCH',selected=null;
 if(addressed.length===1){level='ADDRESS_UNIQUE';selected=addressed[0];}
 else if(addressed.length>1)level='AMBIGUOUS_ADDRESS';
 else if(candidates.length===1){level='UNIQUE_NO_ADDRESS';selected=candidates[0];}
 else if(candidates.length>1)level='AMBIGUOUS';
 await db.prepare('INSERT INTO kufar_match_proposals(ad_id,proposed_bir_id,level,candidate_count,address_count,area,rooms,floor,address,computed_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(ad_id) DO UPDATE SET proposed_bir_id=excluded.proposed_bir_id,level=excluded.level,candidate_count=excluded.candidate_count,address_count=excluded.address_count,area=excluded.area,rooms=excluded.rooms,floor=excluded.floor,address=excluded.address,computed_at=excluded.computed_at')
 .bind(r.id,selected?.id||null,level,candidates.length,addressed.length,r.area,r.rooms,r.floor,r.address||null,now).run();
}
async function scanProfile(env,profile) {
 const db=env.BIR_DB,now=new Date().toISOString(),scanId=crypto.randomUUID();
 let total=null,seen=0,mw=0;
 const log=async(status,error=null)=>db.prepare('INSERT INTO kufar_import_scans(scan_id,observed_at,profile_id,api_total,seen_total,mw_total,status,error) VALUES(?,?,?,?,?,?,?,?)').bind(scanId,now,profile,total,seen,mw,status,error).run();
 try {
  const state=(await db.prepare('SELECT cursor,page_number FROM kufar_bridge_state WHERE profile_id=?').bind(profile).first())||{cursor:null,page_number:1};
  const cycleState=await db.prepare('SELECT seen_ids_json,pending_missing_json FROM kufar_bridge_seen_state WHERE profile_id=?').bind(profile).first();
  const seenIds=new Set(state.cursor?JSON.parse(cycleState?.seen_ids_json||'[]'):[]);
  const pendingMissing=new Set(JSON.parse(cycleState?.pending_missing_json||'[]'));
  const newest=await fetchPage(profile,null);total=newest.total;
  let cursor=state.cursor||newest.next,page=state.cursor?state.page_number:2;
  const all=new Map(newest.ads.map(ad=>[String(ad.ad_id),ad]));seen+=newest.ads.length;
  for(let i=0;i<deepPageBudget(profile)&&cursor;i++) {const d=await fetchPage(profile,cursor);seen+=d.ads.length;for(const ad of d.ads)all.set(String(ad.ad_id),ad);cursor=d.next;page++;}
  // Do not infer the profile's account_id from an arbitrary first listing.
  await db.prepare('UPDATE kufar_profiles SET last_seen=? WHERE profile_id=?').bind(now,profile).run();
  const rows=[...all.values()].filter(claimed).map(ad=>parsed(ad,profile));mw=rows.length;
  for(const r of rows)seenIds.add(r.id);
  const ids=rows.map(x=>x.id);const previous=new Map();
  for(let i=0;i<ids.length;i+=100){const part=ids.slice(i,i+100);const q=await db.prepare(`SELECT rowid AS rowid,ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present FROM kufar_ads_live WHERE ad_id IN (${part.map(()=>'?').join(',')})`).bind(...part).all();for(const x of q.results)previous.set(x.ad_id,x);}
  const archiveEnabled=env.BIR_ADS_ARCHIVE_ENABLED==='1';
  const archiveIndex=archiveEnabled?await loadProfileArchiveIndex(db,profile):{activeIds:new Set(),inactiveIds:new Set()};
  // Only hydrate rows on the current page. The compact profile index is sufficient
  // for full-cycle disappearance checks; loading every archived row per page
  // would multiply D1 reads for large profiles.
  const archiveIds=ids;
  const profileIndexes=archiveEnabled?new Map([[String(profile),archiveIndex]]):new Map();
  await mergePackedAds(db,archiveIds,previous,env.BIR_ADS_ARCHIVE_ENABLED,profileIndexes);
  const writes=[],proposalRows=[],rehydratedIds=[];let added=0,changed=0;
  for(const r of rows){const old=previous.get(r.id),fields=['price_eur','price_byn','area','rooms','floor','address','title'];
    if(!old){writes.push(db.prepare('INSERT INTO kufar_ads_live(ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)').bind(r.id,profile,now,r.list_time,r.price_eur,r.price_byn,r.area,r.rooms,r.floor,r.address,r.title,r.url,await packRaw(r.raw_json),now,now));writes.push(event(db,r.id,now,scanId,'appeared'));proposalRows.push(r);added++;}
    else {const diffs=fields.filter(k=>String(old[k]??'')!==String(r[k]??''));addYearDifference(old,r,diffs);const returned=!old.present;
     const repairOwner=shouldRepairVerifiedOwner(old.profile_id,profile);
     if(!repairOwner && String(old.profile_id)!==String(profile)) {
       console.warn('KUFAR_VERIFIED_PROFILE_CONFLICT', {ad_id:r.id,stored:old.profile_id,observed:profile});
       continue;
     }
     if(diffs.length||returned){
       const raw=await packRaw(r.raw_json);
       if(old._archived) {writes.push(restorePackedAd(db,old,{profile_id:repairOwner?profile:old.profile_id,observed_at:now,list_time:r.list_time,price_eur:r.price_eur,price_byn:r.price_byn,area:r.area,rooms:r.rooms,floor:r.floor,address:r.address,title:r.title,url:r.url,raw_json:raw,last_seen:now,present:1}));rehydratedIds.push(r.id);}
       else {
         if(repairOwner)writes.push(db.prepare("UPDATE kufar_ads_live SET profile_id=? WHERE ad_id=? AND profile_id LIKE 'account:%'").bind(profile,r.id));
         writes.push(db.prepare('UPDATE kufar_ads_live SET observed_at=?,last_seen=?,price_eur=?,price_byn=?,area=?,rooms=?,floor=?,address=?,title=?,url=?,raw_json=?,present=1 WHERE ad_id=?').bind(now,now,r.price_eur,r.price_byn,r.area,r.rooms,r.floor,r.address,r.title,r.url,raw,r.id));
       }
       for(const k of diffs)writes.push(event(db,r.id,now,scanId,'field_changed',k,JSON.stringify(old[k]??null),JSON.stringify(r[k]??null)));
       if(returned)writes.push(event(db,r.id,now,scanId,'returned'));
       if(returned||diffs.some(k=>['area','rooms','floor','address'].includes(k)))proposalRows.push(r);
       changed++;
     }
    }
  }
  let nextPending=[...pendingMissing],confirmedArchivedMissing=[],liveIds=new Set();
  if(!cursor){
    const liveRows=(await db.prepare('SELECT ad_id,present FROM kufar_ads_live WHERE profile_id=?').bind(profile).all()).results;
    liveIds=new Set(liveRows.map(x=>String(x.ad_id)));
    const liveActiveIds=new Set(liveRows.filter(x=>Number(x.present)===1).map(x=>String(x.ad_id)));
    const knownActive=new Set([...archiveIndex.activeIds,...liveActiveIds]);
    const missing=[...knownActive].filter(id=>!seenIds.has(id));
    nextPending=missing;
    for(const id of missing){
      if(!pendingMissing.has(id))continue;
      if(archiveIndex.activeIds.has(id)&&!liveIds.has(id))confirmedArchivedMissing.push(id);
      else writes.push(db.prepare('UPDATE kufar_ads_live SET present=0 WHERE ad_id=?').bind(id));
      writes.push(event(db,id,now,scanId,'disappeared'));
    }
  }
  await batches(db,writes);
  if(archiveEnabled){
    const liveOverlap=[...new Set([...archiveIndex.activeIds,...archiveIndex.inactiveIds].filter(id=>liveIds.has(id)))];
    const remove=[...new Set([...rehydratedIds,...liveOverlap])];
    if(remove.length||confirmedArchivedMissing.length){
      await updateProfileArchiveIndex(db,profile,archiveIndex,{remove,markInactive:confirmedArchivedMissing},now);
    }
  }
  for(const r of proposalRows)await propose(db,r,now);
  await db.prepare('INSERT INTO kufar_bridge_state(profile_id,cursor,page_number,last_cycle_at,last_success_at) VALUES(?,?,?,?,?) ON CONFLICT(profile_id) DO UPDATE SET cursor=excluded.cursor,page_number=excluded.page_number,last_cycle_at=COALESCE(excluded.last_cycle_at,kufar_bridge_state.last_cycle_at),last_success_at=excluded.last_success_at')
   .bind(profile,cursor,page,cursor?null:now,now).run();
  await db.prepare('INSERT INTO kufar_bridge_seen_state(profile_id,seen_ids_json,pending_missing_json) VALUES(?,?,?) ON CONFLICT(profile_id) DO UPDATE SET seen_ids_json=excluded.seen_ids_json,pending_missing_json=excluded.pending_missing_json')
   .bind(profile,JSON.stringify(cursor?[...seenIds]:[]),JSON.stringify(nextPending)).run();
  await log('ok');return {profile,apiTotal:total,fetched:seen,mw,added,changed,nextPage:page};
 }catch(e){await log('rejected',String(e));throw e;}
}
// A market account is a provisional identifier, never evidence of a verified owner.
// Missing IDs share a deliberately unresolved placeholder; no real agent is inferred.
export function marketAccountPlan(account,old,known) {
 const valid=(typeof account==='string'&&account.trim()!=='')||(typeof account==='number'&&Number.isFinite(account));
 const accountId=valid?String(account):null;
 const profile=marketDiscoveryProfile(accountId??'');
 // Market account IDs belong on ad rows, not in the curated profile census.
 // Persisting one profile row per discovered account caused the runaway growth.
 return {accountId,profile,register:false};
}
async function marketAccounts(db,ads) {
 const ids=[...new Set([...ads.values()].map(ad=>marketAccountPlan(ad.account_id,null,new Set()).profile))];
 const known=new Set();
 for(let i=0;i<ids.length;i+=100) {
  const page=ids.slice(i,i+100);
  const rows=(await db.prepare(`SELECT profile_id FROM kufar_profiles WHERE profile_id IN (${page.map(()=>'?').join(',')})`).bind(...page).all()).results;
  for(const row of rows)known.add(String(row.profile_id));
 }
 return known;
}
// Atomic batches keep each ad and its new profile together. The INSERT itself
// also checks the persisted owner, so an existing card cannot create an orphan.
// An account_id already owned by another profile is retained in raw_json only.
export function linkedMarketProfile(db,plan,adId,company,contact,now) {
 return db.prepare(`INSERT OR IGNORE INTO kufar_profiles(profile_id,account_id,company,contact_names,source,enabled,first_seen,last_seen)
 SELECT ?,CASE WHEN ? IS NULL OR EXISTS(SELECT 1 FROM kufar_profiles WHERE account_id=? AND profile_id<>?) THEN NULL ELSE ? END,?,?,'market_discovery',1,?,?
 WHERE EXISTS(SELECT 1 FROM kufar_ads_live WHERE ad_id=? AND profile_id=?)`)
 .bind(plan.profile,plan.accountId,plan.accountId,plan.profile,plan.accountId,company,contact,now,now,adId,plan.profile);
}
export async function marketBatches(db,groups) {
 let batch=[],positions=[],discovered=0;
 const flush=async()=>{if(!batch.length)return;const results=await db.batch(batch);for(const i of positions)discovered+=Number(results[i]?.meta?.changes||0);batch=[];positions=[];};
 for(const g of groups){if(g.writes.length>35)throw Error('Market group too large');if(batch.length+g.writes.length>35)await flush();if(g.profileStatement)positions.push(batch.length+g.writes.length-1);batch.push(...g.writes);}
 await flush();return discovered;
}
async function scanMarket(env) {
 const db=env.BIR_DB,now=new Date().toISOString(),scanId=crypto.randomUUID();let cursor=null,total=null,seen=0,mw=0,added=0,changed=0;
 try {
  const state=(await db.prepare("SELECT cursor,page_number FROM kufar_bridge_state WHERE profile_id='market'").first())||{cursor:null,page_number:MARKET_PAGES+1};
  const ads=new Map();for(let i=0;i<MARKET_PAGES;i++){const p=await fetchMarket(cursor);total=p.total;seen+=p.ads.length;for(const ad of p.ads)if(ad.company_ad&&claimed(ad))ads.set(String(ad.ad_id),ad);cursor=p.next;if(!cursor)break;}
  let deepCursor=state.cursor||cursor,deepPage=state.cursor?state.page_number:MARKET_PAGES+1;
  for(let i=0;i<MARKET_PAGES&&deepCursor;i++){const p=await fetchMarket(deepCursor);seen+=p.ads.length;for(const ad of p.ads)if(ad.company_ad&&claimed(ad))ads.set(String(ad.ad_id),ad);deepCursor=p.next;deepPage++;}
  mw=ads.size;const accounts=new Set();
  const ids=[...ads.keys()],prior=new Map();for(let i=0;i<ids.length;i+=100){const part=ids.slice(i,i+100);const q=await db.prepare(`SELECT rowid AS rowid,ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present FROM kufar_ads_live WHERE ad_id IN (${part.map(()=>'?').join(',')})`).bind(...part).all();for(const x of q.results)prior.set(x.ad_id,x);}
  const marketCandidatePlans=new Map([...ads.values()].map(ad=>[String(ad.ad_id),marketAccountPlan(ad.account_id,prior.get(String(ad.ad_id)),accounts)]));
  const marketArchiveIndexes=env.BIR_ADS_ARCHIVE_ENABLED==='1'
    ? await loadProfileArchiveIndexes(db,[...marketCandidatePlans.values()].map(plan=>plan.profile))
    : new Map();
  await mergePackedAds(db,ids,prior,env.BIR_ADS_ARCHIVE_ENABLED,marketArchiveIndexes);
  const marketPlans=new Map([...ads.values()].map(ad=>[String(ad.ad_id),marketAccountPlan(ad.account_id,prior.get(String(ad.ad_id)),accounts)]));
  const groups=[],proposals=[],rehydratedByProfile=new Map();
  for(const ad of ads.values()){const old=prior.get(String(ad.ad_id)),plan=marketPlans.get(String(ad.ad_id)),profile=plan.profile,r=parsed(ad,profile),writes=[];
    if(!old){writes.push(db.prepare('INSERT INTO kufar_ads_live(ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)').bind(r.id,profile,now,r.list_time,r.price_eur,r.price_byn,r.area,r.rooms,r.floor,r.address,r.title,r.url,await packRaw(r.raw_json),now,now));writes.push(event(db,r.id,now,scanId,'appeared'));proposals.push(r);added++;}
    else {const diffs=['price_eur','price_byn','area','rooms','floor','address','title'].filter(k=>String(old[k]??'')!==String(r[k]??''));addYearDifference(old,r,diffs);const returned=!old.present;
      if(old._archived&&(diffs.length||plan.register||returned)){
        if(diffs.length)writes.push(restorePackedAd(db,old,{observed_at:now,last_seen:now,price_eur:r.price_eur,price_byn:r.price_byn,area:r.area,rooms:r.rooms,floor:r.floor,address:r.address,title:r.title,url:r.url,raw_json:await packRaw(r.raw_json),present:1}));
        else writes.push(restorePackedAd(db,old,{observed_at:now,last_seen:now,present:1}));
        const archivedProfile=String(old.profile_id);
        const removed=rehydratedByProfile.get(archivedProfile)||[];
        removed.push(String(r.id));rehydratedByProfile.set(archivedProfile,removed);
      } else if(diffs.length||returned) {
        writes.push(db.prepare('UPDATE kufar_ads_live SET observed_at=?,last_seen=?,price_eur=?,price_byn=?,area=?,rooms=?,floor=?,address=?,title=?,url=?,raw_json=?,present=1 WHERE ad_id=?').bind(now,now,r.price_eur,r.price_byn,r.area,r.rooms,r.floor,r.address,r.title,r.url,await packRaw(r.raw_json),r.id));
      }
      if(diffs.length){for(const k of diffs)writes.push(event(db,r.id,now,scanId,'field_changed',k,JSON.stringify(old[k]??null),JSON.stringify(r[k]??null)));if(diffs.some(k=>['area','rooms','floor','address'].includes(k)))proposals.push(r);changed++;}
      if(returned)writes.push(event(db,r.id,now,scanId,'returned'));
    }
    if(plan.register){const p=ad.account_parameters||[];writes.push(linkedMarketProfile(db,plan,r.id,param(p,'name'),param(p,'contact_person'),now));}
    if(writes.length)groups.push({writes,profileStatement:plan.register});
  }
  const discoveredProfiles=await marketBatches(db,groups);for(const r of proposals)await propose(db,r,now);
  if(env.BIR_ADS_ARCHIVE_ENABLED==='1'){
    for(const [profile,remove] of rehydratedByProfile){
      const index=marketArchiveIndexes.get(profile);
      if(index)await updateProfileArchiveIndex(db,profile,index,{remove},now);
    }
  }
  await db.prepare("INSERT INTO kufar_bridge_state(profile_id,cursor,page_number,last_cycle_at,last_success_at) VALUES('market',?,?,?,?) ON CONFLICT(profile_id) DO UPDATE SET cursor=excluded.cursor,page_number=excluded.page_number,last_cycle_at=excluded.last_cycle_at,last_success_at=excluded.last_success_at").bind(deepCursor,deepPage,deepCursor?null:now,now).run();
  await db.prepare('INSERT INTO kufar_import_scans(scan_id,observed_at,profile_id,api_total,seen_total,mw_total,status,error) VALUES(?,?,?,?,?,?,?,NULL)').bind(scanId,now,'market',total,seen,mw,'ok').run();
  return {apiTotal:total,fetched:seen,mw,added,changed,discoveredProfiles,nextPage:deepPage};
 }catch(e){await db.prepare('INSERT INTO kufar_import_scans(scan_id,observed_at,profile_id,api_total,seen_total,mw_total,status,error) VALUES(?,?,?,?,?,?,?,?)').bind(scanId,now,'market',total,seen,mw,'rejected',String(e)).run();throw e;}
}
// Schedule by the last successful poll, not by the last changed listing.
const HALF_HOUR_PROFILES = new Set(['11077002','11080367','8517496','11162944','10704279']);
export function profileIntervalMinutes(profile) {
  return String(profile)==='11093294' ? 15 : HALF_HOUR_PROFILES.has(String(profile)) ? 30 : 60;
}
export function profileDue(profile,lastSuccess,now=Date.now()) {
  const t=Date.parse(lastSuccess || '');
  return !Number.isFinite(t) || now-t>=profileIntervalMinutes(profile)*60000;
}
export async function scan(env,group=null,priorityProfiles=[]) {
  if(!env.BIR_DB)throw Error('BIR_DB missing');
  await ensureSchema(env.BIR_DB);
  const profiles=(await env.BIR_DB.prepare("SELECT p.profile_id,s.last_success_at FROM kufar_profiles p LEFT JOIN kufar_bridge_state s ON s.profile_id=p.profile_id WHERE p.enabled=1 AND p.source='v7_census' ORDER BY p.profile_id").all()).results;
  const now=Date.now();
  const selected=profiles.filter(p=>profileDue(p.profile_id,p.last_success_at,now))
    .sort((a,b)=>profileIntervalMinutes(a.profile_id)-profileIntervalMinutes(b.profile_id)||a.profile_id.localeCompare(b.profile_id));
  const results=[],failures=[];
  for(const p of selected) {
    try { results.push(await scanProfile(env,p.profile_id)); }
    catch(e) { failures.push({profile:p.profile_id,error:String(e)}); }
  }
  let market=null;
  try { market=await scanMarket(env); }
  catch(e) { failures.push({profile:'market',error:String(e)}); }
  return {ok:failures.length===0,profilesTotal:profiles.length,selectedProfiles:selected.length,results,failures,market};
}
export default {async fetch(request,env){const u=new URL(request.url),path=u.pathname;if(path==='/health')return Response.json({ok:true,service:'kufar-bir-bridge',profileCoverage:'v7-census-plus-market'});if(path!=='/scan'||request.method!=='POST')return new Response('Not found',{status:404});if(!env.BRIDGE_SCAN_TOKEN||request.headers.get('authorization')!==`Bearer ${env.BRIDGE_SCAN_TOKEN}`)return new Response('Unauthorized',{status:401});try{const g=u.searchParams.get('group');return Response.json(await scan(env,g==='0'||g==='1'?Number(g):null));}catch(e){return Response.json({ok:false,error:String(e)},{status:503});}},async scheduled(_event,env,ctx){ctx.waitUntil(scan(env));}};

