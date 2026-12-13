// The endpoint can be changed without touching historical D1 data.
const BASE = new URL((typeof process !== 'undefined' ? process.env?.BIR_AJAX_BASE_URL : null) || 'https://birby.by/ajax/').href;
const REFERER = new URL('/', BASE).href;
const PROJECT = 'Minsk World';
const RESIDENTIAL = new Set(['Апартаменты', 'Квартира', 'Пентхаус']);
const DETAIL_LIMIT = 24;
const norm = s => String(s ?? '').replace(/&nbsp;|&#160;/gi, ' ').replace(/&amp;/gi, '&').replace(/&quot;/gi, '"').replace(/&#39;/gi, "'").replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();

const BIR_REQUEST_TIMEOUT_MS = 15000;
const BIR_REQUEST_ATTEMPTS = 3;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

export function sourceErrorKind(error) {
  const code=String(error?.cause?.code??error?.code??'');
  const message=String(error?.cause?.message??error?.message??error);
  if(/CERT_|SELF_SIGNED|UNABLE_TO_VERIFY|TLS|certificate/i.test(code+' '+message)) return 'tls';
  if(error?.status===429||error?.status>=500) return 'temporary_http';
  if(error?.status>=400) return 'permanent_http';
  if(error?.name==='TimeoutError'||error?.name==='AbortError'||/ETIMEDOUT|ECONNRESET|ECONNREFUSED|EAI_AGAIN|ENOTFOUND|fetch failed|network/i.test(code+' '+message)) return 'network';
  return 'other';
}

export async function bir(path, params, request=fetch, wait=sleep) {
  let lastError;
  for (let attempt=1; attempt<=BIR_REQUEST_ATTEMPTS; attempt++) {
    try {
      const response=await request(BASE+path,{
        method:'POST',
        headers:{'Content-Type':'application/x-www-form-urlencoded','X-Requested-With':'XMLHttpRequest','Referer':REFERER,'User-Agent':'Mozilla/5.0'},
        body:new URLSearchParams(params),
        signal:AbortSignal.timeout(BIR_REQUEST_TIMEOUT_MS)
      });
      if(response.ok) return await response.text();
      const error=Error('Bir '+path+': HTTP '+response.status);
      error.status=response.status;
      throw error;
    } catch(error) {
      lastError=error;
      const kind=sourceErrorKind(error);
      if(kind!=='network'&&kind!=='temporary_http') break;
      if(attempt<BIR_REQUEST_ATTEMPTS) await wait(attempt*1000);
    }
  }
  const kind=sourceErrorKind(lastError);
  const error=Error('Bir '+path+' ['+kind+']: '+String(lastError?.message??lastError)+' '+String(lastError?.cause?.code??''));
  error.kind=kind;
  throw error;
}

export async function readInventory(request=bir,wait=sleep) {
  const form={'object[]':PROJECT};
  for(let attempt=1;attempt<=2;attempt++) {
    // Wait for all three requests to finish before starting any replacement round.
    const responses=await Promise.allSettled([
      request('get-number-of-objects-for-pc/',form),
      request('get-search-objects-in-building/',{...form,orderby:'nomerPomeschenia',ascdesc:'ASC',limit:'5000'}),
      request('get-search-objects-in-building/',{...form,orderby:'nomerPomeschenia',ascdesc:'DESC',limit:'5000'})
    ]);
    const failed=responses.filter(r=>r.status==='rejected');
    if(failed.length) throw failed.find(r=>r.reason?.kind==='tls'||r.reason?.kind==='permanent_http')?.reason??failed[0].reason;
    const [counter,html,reverseHtml]=responses.map(r=>r.value);
    const count=Number(counter.trim());
    const rows=parseRows(html),reverse=parseRows(reverseHtml),parsed=rows.length;
    const ids=new Set(rows.map(r=>r.id));
    if(counter.trim()!==''&&Number.isInteger(count)&&count>=parsed&&parsed>0&&parsed<=5000&&parsed===reverse.length&&reverse.every(r=>ids.has(r.id))) return {count,rows};
    const error=Error('Incomplete Bir table: counter='+count+', asc='+parsed+', desc='+reverse.length);
    if(attempt===2) throw error;
    await wait(2000);
  }
}

export function parseRows(html) {
  const rows = [];
  for (const row of html.matchAll(/<tr\b[^>]*data-loadobject="([0-9a-f-]{36})"[^>]*>[\s\S]*?<\/tr>/gi)) {
    const cells = [...row[0].matchAll(/<td\b[^>]*>([\s\S]*?)<\/td>/gi)].map(x => norm(x[1]));
    if (cells.length < 7 || !cells[1]) throw Error('Unexpected Bir row structure');
    const prices_eur=[...row[0].matchAll(/<span\b[^>]*\btprice\b[^>]*>([\s\S]*?)<\/span>/gi)]
      .map(x=>Number(norm(x[1]).replace(/[^0-9.,]/g,'').replace(',','.')));
    if(!prices_eur.length || prices_eur.some(x=>!Number.isFinite(x))) throw Error('Cannot verify Bir EUR prices');
    rows.push({id:row[1],house:cells[1],number:cells[0],floor:cells[3],area:cells[5],rooms:cells[6],prices_eur,raw_cells_json:JSON.stringify(cells),raw_html:row[0]});
  }
  if (rows.length !== new Set(rows.map(x=>x.id)).size) throw Error('Duplicate Bir ID');
  return rows;
}

function listing(r, seen) {
  return {id:r.id,house:r.house,number:r.number,area:r.area,floor:r.floor,rooms:r.rooms,prices_eur:r.prices_eur,raw_cells_json:r.raw_cells_json,raw_html:r.raw_html,seen_utc:seen};
}


// Ignore only request-local comparison controls and paired BYN display amounts.
export function stableListingHtml(html) {
  if(typeof html!=='string') return null;
  return html.replace(/(\bdata-favourite-id-table\s*=\s*")[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(")/gi,'$1$2')
    .replace(/(<p\b[^>]*>\s*)[0-9][0-9 \u00a0\u202f.,]*(\s*<i\b[^>]*class="nbrb-icon nbrb-icon-byn"[^>]*>\s*<\/i>\s*<\/p>)(?=\s*<span\b[^>]*class="[^"]*\btprice\b[^"]*"[^>]*>\s*[0-9][0-9 \u00a0\u202f.,]*\s*€\s*<\/span>)/gi,'$1[BYN]$2');
}
function htmlCells(html) {
  return JSON.stringify([...html.matchAll(/<td\b[^>]*>([\s\S]*?)<\/td>/gi)].map(x=>norm(x[1])));
}
export function listingDifferences(before,after) {
  const fields=['house','number','area','floor','rooms'];
  const deltas=fields.filter(k=>String(before[k]??'')!==String(after[k]??''));
  const oldHtml=stableListingHtml(before.raw_html),newHtml=stableListingHtml(after.raw_html);
  const comparable=oldHtml!==null&&newHtml!==null&&
    htmlCells(before.raw_html)===before.raw_cells_json&&htmlCells(after.raw_html)===after.raw_cells_json;
  if(before.raw_cells_json!==after.raw_cells_json&&(!comparable||htmlCells(oldHtml)!==htmlCells(newHtml))) deltas.push('raw_cells_json');
  // The deployed trigger ignores raw_cells_json noise. Record a genuine EUR
  // price transition separately, even when it also changes the visible cells.
  if(JSON.stringify(before.prices_eur??null)!==JSON.stringify(after.prices_eur??null)) deltas.push('prices_eur');
  return {deltas,htmlChanged:comparable?oldHtml!==newHtml:before.raw_html!==after.raw_html};
}

export function parseDetail(raw, id, oldDetail) {
  const d=JSON.parse(raw);
  if (!d || d.id !== id || d.object !== PROJECT) throw Error('Wrong ID or project in Bir detail');
  const image=d.image;
  if (typeof image === 'string') {
    d.image_metadata={present:image.startsWith('data:'),encoded_characters:image.length};
    if (oldDetail?.image && typeof oldDetail.image === 'object') d.image=oldDetail.image;
    else delete d.image;
  }
  return d;
}

function event(db, id, now, scanId, type, field=null, oldValue=null, newValue=null) {
  return db.prepare('INSERT INTO bir_events(object_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)')
    .bind(id,now,type,field,oldValue,newValue,scanId);
}
export async function batches(db, groups) {
  if(groups.some(g=>g.length>40)) throw Error('oversize Bir object bundle');
  let batch=[];
  for(const g of groups){
    if(batch.length+g.length>40){await db.batch(batch);batch=[];}
    batch.push(...g);
  }
  if(batch.length)await db.batch(batch);
}

// Always advance the oldest-card queue. Listing HTML (including BYN and
// presentation-only changes) must never restart the queue at the first 24 IDs.
export function detailTargets(previous, seen, limit=DETAIL_LIMIT) {
  return previous.filter(x=>seen.has(x.id))
    .sort((a,b)=>String(a.detail_fetched_at??'').localeCompare(String(b.detail_fetched_at??'')) || a.id.localeCompare(b.id))
    .slice(0,limit);
}

async function detailGroup(db, old, now, scanId) {
  const before=old.detail_json?JSON.parse(old.detail_json):null;
  const detail=parseDetail(await bir('get-object-by-tablerow-click/',{objectid:old.id}),old.id,before);
  if(!RESIDENTIAL.has(detail.vid)) throw Error('Previously residential ID now has non-residential type');
  const updates=[db.prepare('UPDATE bir_objects SET detail_json=?,detail_fetched_at=? WHERE id=? AND (detail_fetched_at IS NULL OR detail_fetched_at<=?)')
    .bind(JSON.stringify(detail),now,old.id,now)];
  if(before) for(const key of new Set([...Object.keys(before),...Object.keys(detail)])) {
    if(key==='image'||key==='image_metadata'||key==='catalog_checked_at'||/byn$/i.test(key)) continue;
    if(JSON.stringify(before[key]??null)!==JSON.stringify(detail[key]??null))
      updates.push(event(db,old.id,now,scanId,'detail_changed',key,JSON.stringify(before[key]??null),JSON.stringify(detail[key]??null)));
  }
  return updates;
}
async function refreshDetail(db,old,now,scanId){await batches(db,[await detailGroup(db,old,now,scanId)]);}

// Runs in GitHub Actions, outside the Workers free-plan subrequest budget.
// Every active card is fetched; failed requests leave the previous record and
// timestamp untouched and fail the job, rather than reporting a successful sweep.
export async function refreshAllDetails(env) {
  if(!env.BIR_DB||!env.SHARED_DB)throw Error('Bir split bindings missing');
  const db=env.BIR_DB, shared=env.SHARED_DB, startedAt=new Date().toISOString(), scanId=crypto.randomUUID();
  const rows=(await db.prepare('SELECT * FROM bir_objects WHERE present=1').all()).results;
  let cursor=0, details=0; let errors=[]; let quotaStopped=false;
  await shared.prepare('INSERT OR REPLACE INTO service_state(key,value,updated_at) VALUES(?,?,?)')
    .bind('bir_detail_refresh',JSON.stringify({status:'running',startedAt,total:rows.length}),startedAt).run();
  let detailWriteBatches=0,detailRetries=0;
  function failed(old,error){
    errors.push({id:old.id,error:String(error)});
    if(/quota|daily.*limit|free tier|write budget/i.test(String(error)))quotaStopped=true;
  }
  // Keep the original four concurrent fetchers. Commit complete object/event
  // groups in bounded transactions, reducing revision writes without dropping
  // a card or shortening its data. Each group's failure is retryable.
  while(cursor<rows.length&&!quotaStopped){
    const window=rows.slice(cursor,cursor+20);cursor+=window.length;
    let pos=0;const ready=[];
    await Promise.all(Array.from({length:4},async()=>{
      while(pos<window.length&&!quotaStopped){
        const old=window[pos++];
        try{
          const group=await detailGroup(db,old,new Date().toISOString(),scanId);
          if(group.length>40)throw Error('oversize Bir object bundle');
          ready.push({old,group});
        }catch(error){failed(old,error);}
      }
    }));
    let pack=[],size=0;
    async function flush(){
      if(!pack.length)return;
      const current=pack;pack=[];size=0;
      if(quotaStopped)return;
      detailWriteBatches++;
      try{await db.batch(current.flatMap(x=>x.group));details+=current.length;}
      catch(error){for(const x of current)failed(x.old,error);}
    }
    for(const entry of ready){
      if(size+entry.group.length>40)await flush();
      pack.push(entry);size+=entry.group.length;
    }
    await flush();
    if(details&&details%100===0)console.log(JSON.stringify({detailProgress:details,total:rows.length}));
  }
  if(!quotaStopped&&errors.length){
    const failedIds=new Set(errors.map(e=>e.id));errors=[];
    for(const old of rows.filter(r=>failedIds.has(r.id))){
      try{
        // Re-read current committed state: a lost acknowledgement must not
        // duplicate history if the prior batch actually committed.
        const current=await db.prepare('SELECT * FROM bir_objects WHERE id=?').bind(old.id).first();
        if(!current)throw Error('Detail row disappeared during retry');
        detailRetries++;detailWriteBatches++;
        await refreshDetail(db,current,new Date().toISOString(),scanId);details++;
      }catch(error){failed(old,error);if(quotaStopped)break;}
    }
  }
  const verify=(await db.prepare("SELECT COUNT(*) total,SUM(CASE WHEN detail_fetched_at IS NOT NULL AND julianday(detail_fetched_at)>=julianday(?) THEN 1 ELSE 0 END) fresh FROM bir_objects WHERE present=1").bind(startedAt).all()).results[0];
  const result={ok:!quotaStopped&&verify.total>0&&verify.fresh===verify.total,scanId,startedAt,finishedAt:new Date().toISOString(),total:rows.length,details,activeTotal:verify.total,activeFresh:verify.fresh,quotaStopped,errors,detailWriteBatches,detailRetries};
  await shared.prepare('INSERT OR REPLACE INTO service_state(key,value,updated_at) VALUES(?,?,?)')
    .bind('bir_detail_refresh',JSON.stringify({...result,status:result.ok?'ok':'failed'}),result.finishedAt).run();
  return result;
}

export async function scan(env) {
  if (!env.BIR_DB) throw Error('BIR_DB binding missing');
  const db=env.BIR_DB, now=new Date().toISOString(), scanId=crypto.randomUUID();
  let count=null, parsed=0;
  const log=async(status,error=null)=>db.prepare('INSERT INTO bir_scans(scan_id,house,checked_at,source_count,parsed_count,status,error) VALUES(?,?,?,?,?,?,?)')
    .bind(scanId,PROJECT,now,count,parsed,status,error).run();
  try {
    const inventory=await readInventory();
    count=inventory.count;
    const rows=inventory.rows; parsed=rows.length;
    const previous=(await db.prepare('SELECT * FROM bir_objects').all()).results;
    const byId=new Map(previous.map(x=>[x.id,x]));
    const excluded=new Set((await db.prepare('SELECT id FROM bir_excluded').all()).results.map(x=>x.id));
    const active=previous.filter(x=>x.present).length;
    if(parsed < active * 0.9) throw Error(`Suspicious drop: rows=${parsed}, active=${active}`);
    // A domain migration must not reclassify the old stock as disappeared/new.
    // Reject before ANY object/event writes when object identities don't align.
    if(active >= 100) {
      const knownPresent=new Set(previous.filter(x=>x.present).map(x=>x.id));
      const shared=rows.filter(x=>knownPresent.has(x.id)).length;
      if(shared < Math.ceil(active * 0.9))
        throw Error(`Bir migration ID mismatch: shared=${shared}, active=${active}, parsed=${parsed}; no inventory writes`);
    }
    const seen=new Set();
    const groups=[];let appeared=0, changed=0, excludedNew=0, presentationOnly=0;
    for(const r of rows) {
      if(excluded.has(r.id)) continue;
      const writes=[];groups.push(writes);
      const old=byId.get(r.id);
      if(!old) {
        // New houses are accepted; only the detail card can confirm the project and property type.
        const detail=parseDetail(await bir('get-object-by-tablerow-click/',{objectid:r.id}),r.id,null);
        if(!RESIDENTIAL.has(detail.vid)) {
          writes.push(db.prepare('INSERT OR IGNORE INTO bir_excluded(id,project,type,first_seen) VALUES(?,?,?,?)').bind(r.id,detail.object,String(detail.vid??''),now));
          excludedNew++;
          continue;
        }
        writes.push(db.prepare('INSERT INTO bir_objects(id,house,listing_json,detail_json,first_seen,last_seen,present,missing_checks,detail_fetched_at) VALUES(?,?,?,?,?,?,1,0,?)')
          .bind(r.id,r.house,JSON.stringify(listing(r,now)),JSON.stringify(detail),now,now,now));
        writes.push(event(db,r.id,now,scanId,'appeared')); appeared++;
        seen.add(r.id);
        continue;
      }
      seen.add(r.id);
      const before=JSON.parse(old.listing_json), after=listing(r,before.seen_utc);
      const {deltas,htmlChanged}=listingDifferences(before,after);
      if(!deltas.length&&!htmlChanged&&(before.raw_html!==r.raw_html||before.raw_cells_json!==after.raw_cells_json)) presentationOnly++;
      if(deltas.length || htmlChanged || !old.present || old.missing_checks) {
        after.seen_utc=now;
        writes.push(db.prepare('UPDATE bir_objects SET house=?,listing_json=?,last_seen=?,present=1,missing_checks=0 WHERE id=?')
          .bind(r.house,JSON.stringify(after),now,r.id));
        for(const k of deltas) writes.push(event(db,r.id,now,scanId,'field_changed',k,JSON.stringify(before[k]??null),JSON.stringify(after[k]??null)));
        if(!deltas.length && htmlChanged) writes.push(event(db,r.id,now,scanId,'listing_changed','raw_html'));
        if(!old.present) writes.push(event(db,r.id,now,scanId,'returned'));
        changed++;
      }
    }
    for(const old of previous) if(!seen.has(old.id)) {
      // Confirmed absent objects remain in history; do not rewrite their counters on later scans.
      if (!old.present && old.missing_checks >= 2) continue;
      const writes=[];groups.push(writes);
      const misses=old.missing_checks+1;
      writes.push(db.prepare('UPDATE bir_objects SET missing_checks=?,present=? WHERE id=?')
        .bind(misses,misses>=2?0:old.present,old.id));
      if(misses===2 && old.present) writes.push(event(db,old.id,now,scanId,'disappeared_from_listing'));
    }
    await batches(db,groups);
    const targets=detailTargets(previous,seen);
    let details=0,detailErrors=0;
    if(env.STAGE29_NATIVE_BATCH_DETAILS===true){
      // Independent native execution uses the same 24 requests, in the same
      // order. Group already-fetched object/event bundles to fit D1's call
      // limit. A failed transaction leaves those cards due for the next tick.
      let pack=[],size=0;
      const isQuota=e=>/quota|daily.*limit|free tier|write budget|per-invocation budget/i.test(String(e));
      const flush=async()=>{
        if(!pack.length)return;
        const current=pack;pack=[];size=0;
        try{await db.batch(current.flatMap(x=>x.group));details+=current.length;}
        catch(e){detailErrors+=current.length;console.warn('Bir detail transaction failed:',current.length,String(e).slice(0,180));if(isQuota(e))throw e;}
      };
      for(const r of targets){
        let group;
        try{group=await detailGroup(db,byId.get(r.id),now,scanId);if(group.length>40)throw Error('oversize Bir object bundle');}
        catch(e){detailErrors++;console.warn('Bir detail failed:',r.id,String(e).slice(0,180));if(isQuota(e))throw e;continue;}
        if(size+group.length>40)await flush();
        pack.push({group});size+=group.length;
      }
      await flush();
    }else{
      for(const r of targets) {
        const old=byId.get(r.id);
        try {
          await refreshDetail(db,old,now,scanId); details++;
        } catch(error) { detailErrors++; console.warn('Bir detail failed:',r.id,String(error).slice(0,250)); if(/quota|daily.*limit|free tier|write budget/i.test(String(error))) throw error; }
      }
    }
    await log('ok',detailErrors?`Detail retries needed: ${detailErrors}`:null);
    return {ok:true,scanId,sourceCount:count,parsed,appeared,changed,excludedNew,details,detailErrors,presentationOnly};
  } catch(e) {
    try { await log('rejected',String(e)); } catch(logError) { console.error('Bir rejection log failed:',String(logError)); }
    throw e;
  }
}

export default {
  async fetch(request,env) {
    const path=new URL(request.url).pathname;
    if(path==='/health') return Response.json({ok:true,service:'bir-history-residential',project:PROJECT});
    if(path!=='/scan'||request.method!=='POST') return new Response('Not found',{status:404});
    if(!env.BIR_SCAN_TOKEN||request.headers.get('authorization')!==`Bearer ${env.BIR_SCAN_TOKEN}`) return new Response('Unauthorized',{status:401});
    try{return Response.json(await scan(env));}catch(e){return Response.json({ok:false,error:String(e)},{status:503});}
  },
  async scheduled(_event,env,ctx) {ctx.waitUntil(scan(env));}
};
