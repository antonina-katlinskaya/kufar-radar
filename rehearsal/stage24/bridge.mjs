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
  // Keep the fields consumed directly by the SQL employee view.
  for(const k of ['account_id','account_parameters'])if(Object.hasOwn(obj,k))envelope[k]=obj[k];
  if(Object.hasOwn(obj,'ad_parameters'))envelope.ad_parameters=(obj.ad_parameters||[]).filter(x=>x&&['category','year_built'].includes(x.p));
  const result=JSON.stringify(envelope);
  return new TextEncoder().encode(result).length<bytes.length?result:raw;
}
const API='https://cre-api.kufar.by/ads-search/v1/engine/v2/search/rendered-paginated';
const MARKET_PAGES=3;
const storedYear = "raw_json";
function yearBuilt(raw) {
  const value=param(raw?.ad_parameters,'year_built');
  return value==null ? null : String(value);
}
function listingCategory(raw) {
  return String(raw.category??param(raw.ad_parameters,'category')??'');
}
// The existing FX guard suppresses pure BYN recalculation. If a category
// or year also changes, retain the previous BYN amount for that one update
// so the guard cannot suppress the genuine raw-payload transition.
function updateByn(old,row,diffs,returned) {
  return !returned && diffs.some(k=>k==='category'||k==='year_built') &&
    diffs.every(k=>['price_byn','category','year_built'].includes(k))
    ? old.price_byn : row.price_byn;
}
function addYearDifference(old,row,diffs) {
  const before=JSON.parse(old.raw_json),after=JSON.parse(row.raw_json);
  old.year_built=yearBuilt(before);
  row.year_built=yearBuilt(after);
  if(old.year_built!==row.year_built)diffs.push('year_built');
  old.category=listingCategory(before);row.category=listingCategory(after);
  if(old.category!==row.category)diffs.push('category');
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
// Explicit ad bundles; no SQL introspection.
async function batches(db,groups) {
 if(groups.some(g=>g.length>35))throw Error('oversize ad bundle');
 if(typeof db.batchGroups==='function')return db.batchGroups(groups);
 let batch=[];
 for(const g of groups){if(batch.length+g.length>35){await db.batch(batch);batch=[];}batch.push(...g);}
 if(batch.length)await db.batch(batch);
}
function enqueue(db,r,version){
 // Store only the input fields read by propose; full raw data remains in kufar_ads_live.
 const raw=JSON.parse(r.raw_json);
 const payload={id:r.id,area:r.area,rooms:r.rooms,floor:r.floor,address:r.address,raw_json:JSON.stringify({category:raw.category,ad_parameters:(raw.ad_parameters||[]).filter(x=>x?.p==='category')})};
 return db.prepare("INSERT INTO pending_proposals(ad_id,version,payload) VALUES(?,?,?) ON CONFLICT(ad_id) DO UPDATE SET version=excluded.version,payload=excluded.payload WHERE excluded.version>pending_proposals.version").bind(r.id,version,JSON.stringify(payload));
}
async function drain(env,limit=100){
 if(!Number.isInteger(limit)||limit<1||limit>100)throw Error('Invalid drain limit');
 const db=env.ADS_DB;
 const pending=(await db.prepare("SELECT ad_id,version,payload FROM pending_proposals ORDER BY version,ad_id LIMIT "+limit).all()).results;
 let processed=0,acks=[];
 async function flush(){
  if(!acks.length)return;
  const part=acks;acks=[];
  await db.batch(part);processed+=part.length;
 }
 for(const p of pending){
  try{await propose(env.BIR_DB,env.BRIDGE_DB,JSON.parse(p.payload),p.version);}
  catch(error){await flush();throw error;}
  // Every target version is durable before its conditional acknowledgement.
  // Losing an acknowledgement remains safe: replay is version-idempotent.
  acks.push(db.prepare("DELETE FROM pending_proposals WHERE ad_id=? AND version=?").bind(p.ad_id,p.version));
  if(acks.length>=20)await flush();
 }
 await flush();
 return {processed,limitReached:pending.length===limit};
}
// Retry once per full scheduled scan; failure must not block gathering new history.
async function tryDrain(env){
 try { return {ok:true,...await drain(env)}; }
 catch(e){ return {ok:false,error:String(e)}; }
}
async function ensureSchema(db) {
 await db.prepare("CREATE TABLE IF NOT EXISTS kufar_bridge_seen_state(profile_id TEXT PRIMARY KEY,seen_ids_json TEXT NOT NULL,pending_missing_json TEXT NOT NULL)").run();
 await db.prepare("CREATE TABLE IF NOT EXISTS proposal_applied_versions(ad_id TEXT PRIMARY KEY,version TEXT NOT NULL)").run();
}
function event(db,id,now,scanId,type,field=null,oldValue=null,newValue=null) {return db.prepare('INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)').bind(id,now,type,field,oldValue,newValue,scanId);}
const addressTokens=s=>String(s||'').toLowerCase().replaceAll('ё','е').match(/[а-яa-z0-9]+/g)?.filter(x=>!['минск','ул','улица','дом','д','площадь','пл','проспект','пр'].includes(x))||[];
function addressMatch(a,b) {const aa=addressTokens(a),bb=addressTokens(b),nums=new Set(aa.filter(x=>/\d/.test(x)));return !!(nums.size && bb.some(x=>nums.has(x)) && aa.some(x=>bb.includes(x)&&!/\d/.test(x)));}
const MATCH_SQL="SELECT id,house,CAST(json_extract(detail_json,'$.obschPloschad') AS REAL) AS area FROM bir_objects WHERE present=1 AND json_extract(detail_json,'$.comnat')=? AND json_extract(detail_json,'$.etaj')=? AND CAST(json_extract(detail_json,'$.obschPloschad') AS REAL) BETWEEN ? AND ?";
function matchingParams(r){
 const raw=JSON.parse(r.raw_json);
 if(r.area==null||r.rooms==null||r.floor==null||String(raw.category)==='1050'||String(param(raw.ad_parameters,'category'))==='1050')return null;
 return [r.rooms,r.floor,r.area-0.11,r.area+0.11];
}
async function proposalGroup(bir,db,r,now,preloaded) {
 // Keep the high-water mark independent of computed_at: the existing D1
 // trigger deliberately ignores updates with identical matching fields.
 const mark=db.prepare('INSERT INTO proposal_applied_versions(ad_id,version) VALUES(?,?) ON CONFLICT(ad_id) DO UPDATE SET version=excluded.version WHERE excluded.version>proposal_applied_versions.version').bind(r.id,now);
 const raw=JSON.parse(r.raw_json);
 if(r.area==null||r.rooms==null||r.floor==null||String(raw.category)==='1050'||String(param(raw.ad_parameters,'category'))==='1050'){
  // A formerly eligible ad can become commercial or lose an identity field.
  // Remove only its stale current projection, never history, and reject old replay.
  const remove=db.prepare('DELETE FROM kufar_match_proposals WHERE ad_id=? AND computed_at<=? AND NOT EXISTS (SELECT 1 FROM proposal_applied_versions WHERE ad_id=? AND version>=?)').bind(r.id,now,r.id,now);
  return [remove,mark];
 }
 const rows=preloaded===undefined?(await bir.prepare(MATCH_SQL).bind(...matchingParams(r)).all()).results:preloaded;
 const candidates=rows.filter(x=>Number(x.area)===r.area || Math.round((Number(x.area)+1e-9)*10)/10===r.area);
 const addressed=candidates.filter(x=>addressMatch(r.address,HOUSE_ADDRESS[x.house]));
 let level='NO_MATCH',selected=null;
 if(addressed.length===1){level='ADDRESS_UNIQUE';selected=addressed[0];}
 else if(addressed.length>1)level='AMBIGUOUS_ADDRESS';
 else if(candidates.length===1){level='UNIQUE_NO_ADDRESS';selected=candidates[0];}
 else if(candidates.length>1)level='AMBIGUOUS';
 const write=db.prepare('INSERT INTO kufar_match_proposals(ad_id,proposed_bir_id,level,candidate_count,address_count,area,rooms,floor,address,computed_at) SELECT ?,?,?,?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM proposal_applied_versions WHERE ad_id=? AND version>=?) ON CONFLICT(ad_id) DO UPDATE SET proposed_bir_id=excluded.proposed_bir_id,level=excluded.level,candidate_count=excluded.candidate_count,address_count=excluded.address_count,area=excluded.area,rooms=excluded.rooms,floor=excluded.floor,address=excluded.address,computed_at=excluded.computed_at WHERE excluded.computed_at>kufar_match_proposals.computed_at')
 .bind(r.id,selected?.id||null,level,candidates.length,addressed.length,r.area,r.rooms,r.floor,r.address||null,now,r.id,now);
 return [write,mark];
}

async function propose(bir,db,r,now){await db.batch(await proposalGroup(bir,db,r,now));}
// Same version-conditional target and acknowledgement semantics as drain.
// Native-only optimization: one consistent Bir read batch, one atomic
// target batch, then conditional acknowledgement of those exact versions.
async function drainNative(env,limit=20){
 if(!Number.isInteger(limit)||limit<1||limit>20||typeof env.BIR_DB.matchMany!=='function')throw Error('Invalid native drain');
 const ads=env.ADS_DB,bridge=env.BRIDGE_DB;
 const pending=(await ads.prepare("SELECT ad_id,version,payload FROM pending_proposals ORDER BY version,ad_id LIMIT "+limit).all()).results;
 if(!pending.length)return {processed:0,limitReached:false};
 const payloads=pending.map(p=>JSON.parse(p.payload)),params=[],indices=[];
 for(const raw of payloads){const p=matchingParams(raw);indices.push(p?params.length:-1);if(p)params.push(p);}
 const matches=await env.BIR_DB.matchMany(MATCH_SQL,params);
 const writes=[];
 for(let i=0;i<pending.length;i++)writes.push(...await proposalGroup(env.BIR_DB,bridge,payloads[i],pending[i].version,indices[i]<0?[]:matches[indices[i]]));
 await bridge.batch(writes);
 await ads.batch(pending.map(p=>ads.prepare("DELETE FROM pending_proposals WHERE ad_id=? AND version=?").bind(p.ad_id,p.version)));
 return {processed:pending.length,limitReached:pending.length===limit};
}
async function scanProfile(env,profile) {
 const db=env.BRIDGE_DB,adsDb=env.ADS_DB,now=new Date().toISOString(),scanId=crypto.randomUUID();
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
  for(let i=0;i<ids.length;i+=100){const part=ids.slice(i,i+100);const q=await adsDb.prepare(`SELECT ad_id,profile_id,price_eur,price_byn,area,rooms,floor,address,title,present,${storedYear} FROM kufar_ads_live WHERE ad_id IN (${part.map(()=>'?').join(',')})`).bind(...part).all();for(const x of q.results)previous.set(x.ad_id,x);}
  const groups=[];let added=0,changed=0;
  for(const r of rows){const writes=[];groups.push(writes);const old=previous.get(r.id),fields=['price_eur','price_byn','area','rooms','floor','address','title'];
   if(!old){writes.push(adsDb.prepare('INSERT INTO kufar_ads_live(ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)').bind(r.id,profile,now,r.list_time,r.price_eur,r.price_byn,r.area,r.rooms,r.floor,r.address,r.title,r.url,await packRaw(r.raw_json),now,now));writes.push(event(adsDb,r.id,now,scanId,'appeared'));writes.push(enqueue(adsDb,r,now));added++;}
   else {const diffs=fields.filter(k=>String(old[k]??'')!==String(r[k]??''));addYearDifference(old,r,diffs);const returned=!old.present;
    // Recover synthetic market rows using the same ad ID observed in ANY
    // verified numeric profile feed. Metadata-only; no artificial ad event.
    if(shouldRepairVerifiedOwner(old.profile_id,profile))writes.push(adsDb.prepare("UPDATE kufar_ads_live SET profile_id=? WHERE ad_id=? AND profile_id LIKE 'account:%'").bind(profile,r.id));
    else if(String(old.profile_id)!==String(profile)) {
      // Conflicting verified profiles require evidence, not silent reassignment.
      console.warn('KUFAR_VERIFIED_PROFILE_CONFLICT', {ad_id:r.id,stored:old.profile_id,observed:profile});
      continue;
    }
    if(diffs.length||returned){writes.push(adsDb.prepare('UPDATE kufar_ads_live SET observed_at=?,last_seen=?,price_eur=?,price_byn=?,area=?,rooms=?,floor=?,address=?,title=?,url=?,raw_json=?,present=1 WHERE ad_id=?').bind(now,now,r.price_eur,updateByn(old,r,diffs,returned),r.area,r.rooms,r.floor,r.address,r.title,r.url,await packRaw(r.raw_json),r.id));for(const k of diffs)writes.push(event(adsDb,r.id,now,scanId,'field_changed',k,JSON.stringify(old[k]??null),JSON.stringify(r[k]??null)));if(returned)writes.push(event(adsDb,r.id,now,scanId,'returned'));if(returned||diffs.some(k=>['area','rooms','floor','address','category'].includes(k)))writes.push(enqueue(adsDb,r,now));changed++;}
    /* Unchanged ads are already in the snapshot; avoid one D1 write per ad per scan. */}
  }
  let nextPending=[...pendingMissing];
  if(!cursor){const missing=(await adsDb.prepare('SELECT ad_id FROM kufar_ads_live WHERE profile_id=? AND present=1').bind(profile).all()).results.filter(x=>!seenIds.has(x.ad_id));nextPending=missing.map(x=>x.ad_id);for(const x of missing){if(!pendingMissing.has(x.ad_id))continue;const writes=[];groups.push(writes);writes.push(adsDb.prepare('UPDATE kufar_ads_live SET present=0 WHERE ad_id=?').bind(x.ad_id));writes.push(event(adsDb,x.ad_id,now,scanId,'disappeared'));}}
  await batches(adsDb,groups);
  // Cursor and seen-set are one checkpoint; neither may advance alone.
  await db.batch([db.prepare('INSERT INTO kufar_bridge_state(profile_id,cursor,page_number,last_cycle_at,last_success_at) VALUES(?,?,?,?,?) ON CONFLICT(profile_id) DO UPDATE SET cursor=excluded.cursor,page_number=excluded.page_number,last_cycle_at=COALESCE(excluded.last_cycle_at,kufar_bridge_state.last_cycle_at),last_success_at=excluded.last_success_at')
   .bind(profile,cursor,page,cursor?null:now,now),
  db.prepare('INSERT INTO kufar_bridge_seen_state(profile_id,seen_ids_json,pending_missing_json) VALUES(?,?,?) ON CONFLICT(profile_id) DO UPDATE SET seen_ids_json=excluded.seen_ids_json,pending_missing_json=excluded.pending_missing_json')
   .bind(profile,JSON.stringify(cursor?[...seenIds]:[]),JSON.stringify(nextPending))]);
  await log('ok');return {profile,apiTotal:total,fetched:seen,mw,added,changed,nextPage:page};
 }catch(e){await log('rejected',String(e));throw e;}
}
// A market observation is not a verified public profile. Never register a
// second account for an already stored ad whose owner was not changed.
export function shouldRegisterMarketAccount(account, prior, known) {
  if(account==null || String(account).trim()==='') return false;
  return !known.has(String(account)) &&
    (!prior || String(prior.profile_id)===marketDiscoveryProfile(String(account)));
}
async function marketAccounts(db, ads) {
 const ids=[...new Set([...ads.values()].map(ad=>ad.account_id).filter(id=>id!=null).map(String))];
 const accounts=new Map();
 for(let i=0;i<ids.length;i+=100) {
  const page=ids.slice(i,i+100);
  const rows=(await db.prepare(`SELECT profile_id,account_id FROM kufar_profiles WHERE account_id IN (${page.map(()=>'?').join(',')})`).bind(...page).all()).results;
  for(const row of rows) accounts.set(String(row.account_id),row.profile_id);
 }
 return accounts;
}
async function scanMarket(env) {
 const db=env.BRIDGE_DB,adsDb=env.ADS_DB,now=new Date().toISOString(),scanId=crypto.randomUUID();let cursor=null,total=null,seen=0,mw=0,added=0,changed=0;
 try {
  const state=(await db.prepare("SELECT cursor,page_number FROM kufar_bridge_state WHERE profile_id='market'").first())||{cursor:null,page_number:MARKET_PAGES+1};
  const ads=new Map();for(let i=0;i<MARKET_PAGES;i++){const p=await fetchMarket(cursor);total=p.total;seen+=p.ads.length;for(const ad of p.ads)if(ad.company_ad&&claimed(ad))ads.set(String(ad.ad_id),ad);cursor=p.next;if(!cursor)break;}
  let deepCursor=state.cursor||cursor,deepPage=state.cursor?state.page_number:MARKET_PAGES+1;
  for(let i=0;i<MARKET_PAGES&&deepCursor;i++){const p=await fetchMarket(deepCursor);seen+=p.ads.length;for(const ad of p.ads)if(ad.company_ad&&claimed(ad))ads.set(String(ad.ad_id),ad);deepCursor=p.next;deepPage++;}
  mw=ads.size;const accounts=await marketAccounts(db,ads);
  const ids=[...ads.keys()],prior=new Map();for(let i=0;i<ids.length;i+=100){const q=await adsDb.prepare(`SELECT ad_id,profile_id,price_eur,price_byn,area,rooms,floor,address,title,present,${storedYear} FROM kufar_ads_live WHERE ad_id IN (${ids.slice(i,i+100).map(()=>'?').join(',')})`).bind(...ids.slice(i,i+100)).all();for(const x of q.results)prior.set(x.ad_id,x);}
  const groups=[],newProfiles=new Map();
  for(const ad of ads.values()){const writes=[];groups.push(writes);const account=ad.account_id,profile=marketDiscoveryProfile(account),r=parsed(ad,profile),old=prior.get(r.id);if(shouldRegisterMarketAccount(account,old,accounts))newProfiles.set(String(account),ad);
   if(!old){writes.push(adsDb.prepare('INSERT INTO kufar_ads_live(ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)').bind(r.id,profile,now,r.list_time,r.price_eur,r.price_byn,r.area,r.rooms,r.floor,r.address,r.title,r.url,await packRaw(r.raw_json),now,now));writes.push(event(adsDb,r.id,now,scanId,'appeared'));writes.push(enqueue(adsDb,r,now));added++;}
   else {const diffs=['price_eur','price_byn','area','rooms','floor','address','title'].filter(k=>String(old[k]??'')!==String(r[k]??''));addYearDifference(old,r,diffs);const returned=!old.present;if(diffs.length||returned){writes.push(adsDb.prepare('UPDATE kufar_ads_live SET observed_at=?,last_seen=?,price_eur=?,price_byn=?,area=?,rooms=?,floor=?,address=?,title=?,url=?,raw_json=?,present=1 WHERE ad_id=?').bind(now,now,r.price_eur,updateByn(old,r,diffs,returned),r.area,r.rooms,r.floor,r.address,r.title,r.url,await packRaw(r.raw_json),r.id));for(const k of diffs)writes.push(event(adsDb,r.id,now,scanId,'field_changed',k,JSON.stringify(old[k]??null),JSON.stringify(r[k]??null)));if(returned)writes.push(event(adsDb,r.id,now,scanId,'returned'));if(returned||diffs.some(k=>['area','rooms','floor','address','category'].includes(k)))writes.push(enqueue(adsDb,r,now));changed++;}}
  }
  const profileGroups=[];
  for(const [account,ad] of newProfiles){const p=ad.account_parameters||[];profileGroups.push([db.prepare('INSERT OR IGNORE INTO kufar_profiles(profile_id,account_id,company,contact_names,source,enabled,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?)').bind(marketDiscoveryProfile(account),account,param(p,'name'),param(p,'contact_person'),'market_discovery',1,now,now)]);}
  // Persist ads first. A retry can repair the matching missing profile.
  await batches(adsDb,groups);
  await batches(db,profileGroups);
  await db.prepare("INSERT INTO kufar_bridge_state(profile_id,cursor,page_number,last_cycle_at,last_success_at) VALUES('market',?,?,?,?) ON CONFLICT(profile_id) DO UPDATE SET cursor=excluded.cursor,page_number=excluded.page_number,last_cycle_at=excluded.last_cycle_at,last_success_at=excluded.last_success_at").bind(deepCursor,deepPage,deepCursor?null:now,now).run();
  await db.prepare('INSERT INTO kufar_import_scans(scan_id,observed_at,profile_id,api_total,seen_total,mw_total,status,error) VALUES(?,?,?,?,?,?,?,NULL)').bind(scanId,now,'market',total,seen,mw,'ok').run();
  return {apiTotal:total,fetched:seen,mw,added,changed,discoveredProfiles:newProfiles.size,nextPage:deepPage};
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
  if(!env.BIR_DB||!env.ADS_DB||!env.BRIDGE_DB)throw Error("split bindings missing");
  await env.ADS_DB.prepare("CREATE TABLE IF NOT EXISTS pending_proposals(ad_id TEXT PRIMARY KEY,version TEXT NOT NULL,payload TEXT NOT NULL)").run();
  await env.ADS_DB.prepare('CREATE INDEX IF NOT EXISTS pending_proposals_version_ad ON pending_proposals(version,ad_id)').run();
  await ensureSchema(env.BRIDGE_DB);
  const profiles=(await env.BRIDGE_DB.prepare("SELECT p.profile_id,s.last_success_at FROM kufar_profiles p LEFT JOIN kufar_bridge_state s ON s.profile_id=p.profile_id WHERE p.enabled=1 AND p.source='v7_census' ORDER BY p.profile_id").all()).results;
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
  const proposalRecovery=await tryDrain(env);
  return {ok:failures.length===0&&proposalRecovery.ok,profilesTotal:profiles.length,selectedProfiles:selected.length,results,failures,market,proposalRecovery};
}
export default {async fetch(request,env){const u=new URL(request.url),path=u.pathname;if(path==='/health')return Response.json({ok:true,service:'kufar-bir-bridge',profileCoverage:'v7-census-plus-market'});if(path!=='/scan'||request.method!=='POST')return new Response('Not found',{status:404});if(!env.BRIDGE_SCAN_TOKEN||request.headers.get('authorization')!==`Bearer ${env.BRIDGE_SCAN_TOKEN}`)return new Response('Unauthorized',{status:401});try{const g=u.searchParams.get('group');return Response.json(await scan(env,g==='0'||g==='1'?Number(g):null));}catch(e){return Response.json({ok:false,error:String(e)},{status:503});}},async scheduled(_event,env,ctx){ctx.waitUntil(scan(env));}};


export {scanProfile,scanMarket,drain,drainNative,batches,tryDrain,propose};
