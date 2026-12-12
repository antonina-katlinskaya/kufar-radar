// Native D1 copy-on-write candidate for independent Cloudflare execution.
// The same sparse physical layout is used. Original SQL guards run on delta
// tables. No Python, external execution service or baseline write is needed.
// Fail closed for unsupported SQL. This is not a deployed Worker.
const APPEND=new Set(['bir_events','bir_scans','kufar_bridge_events','kufar_import_scans','bir_excluded']);
const ident=s=>{if(!/^[A-Za-z_][A-Za-z0-9_]*$/.test(s))throw Error('Invalid identifier');return '"'+s+'"';};
const chunks=(a,n=75)=>Array.from({length:Math.ceil(a.length/n)},(_,i)=>a.slice(i*n,(i+1)*n));
const unique=a=>[...new Set(a)];
const tomb=t=>'overlay_deleted_'+t;
const S=(sql,params=[])=>({sql,params});
export class NativeBudget{
 constructor(limit=50){this.limit=limit;this.calls=0;this.reads=0;this.writes=0;this.uncertainWrite=false;}
 async batch(db,items){
  if(!items.length)return [];
  if(this.calls>=this.limit)throw Error('D1 per-invocation budget exhausted');
  if(items.some(x=>x.params.length>100||x.sql.length>100000))throw Error('D1 statement bound');
  this.calls++;
  let result;
  const mutating=items.some(x=>!/^SELECT\b/i.test(x.sql));
  try{
   result=await db.batch(items.map(x=>db.prepare(x.sql).bind(...x.params)));
   if(result.length!==items.length||result.some(x=>x.success===false))throw Error('D1 batch rejected');
  }catch(e){if(mutating)this.uncertainWrite=true;throw e;}
  for(const x of result){this.reads+=x.meta?.rows_read||0;this.writes+=x.meta?.rows_written||0;}
  return result.map(x=>x.results||[]);
 }
}
export class NativeOverlay{
 constructor(base,delta,meta,role,budget){
  this.base=base;this.delta=delta;this.meta=Object.fromEntries(Object.entries(meta).filter(([,v])=>v.role===role));this.role=role;this.budget=budget;
 }
 prep(sql,params=[]){return {owner:this,sql,params};}
 prepare(sql){const make=(...params)=>{const stmt=this.prep(sql,params);return {stmt,all:async()=>({results:await this.query(sql,params)}),first:async()=>(await this.query(sql,params))[0]??null,run:()=>this.batch([{stmt}])};};return {...make(),bind:make};}
 read(db,items){if(db===this.base&&items.some(x=>!/^SELECT\b/i.test(x.sql)))throw Error('Baseline write forbidden');return this.budget.batch(db,items);}
 pk(t){const m=this.meta[t];if(!m||m.pk.length!==1)throw Error('Unsupported table/key');return m.pk[0];}
 key(t,row){return row[this.pk(t)];}
 keyQueries(t,keys,fields='*',physical=t){
  const pk=ident(this.pk(t));
  return chunks(unique(keys)).map(a=>S('SELECT '+fields+' FROM '+ident(physical)+' WHERE '+pk+' IN ('+a.map(()=>'?').join(',')+')',a));
 }
 // Batch only the exact existing matching predicate. The immutable baseline
 // and each delta batch share one consistent revision; an override outside
 // the candidate predicate must still suppress its old candidate row.
 async matchMany(sql,parameters){
  const expected="SELECT id,house,CAST(json_extract(detail_json,'$.obschPloschad') AS REAL) AS area FROM bir_objects WHERE present=1 AND json_extract(detail_json,'$.comnat')=? AND json_extract(detail_json,'$.etaj')=? AND CAST(json_extract(detail_json,'$.obschPloschad') AS REAL) BETWEEN ? AND ?";
  if(this.role!=='bir'||sql!==expected||parameters.length>20||parameters.some(p=>p.length!==4))throw Error('Unsupported matching batch');
  if(!parameters.length)return [];
  for(let attempt=0;attempt<3;attempt++){
   const queries=parameters.map(p=>S(sql,p));
   const [old,delta]=await Promise.all([this.read(this.base,queries),this.read(this.delta,[S('SELECT rev FROM overlay_revision WHERE id=1'),...queries,S('SELECT id FROM overlay_deleted_bir_objects LIMIT 513')])]);
   const rev=delta[0][0].rev,fresh=delta.slice(1,-1),dead=delta.at(-1);
   const ids=unique(old.flatMap(rows=>rows.map(r=>r.id)));
   const blocked=new Set(dead.length<=512?dead.map(r=>r.id):[]);
   const probes=[...this.keyQueries('bir_objects',ids,'id')];
   if(dead.length>512)probes.push(...this.keyQueries('bir_objects',ids,'id',tomb('bir_objects')));
   if(probes.length){
    const checked=await this.read(this.delta,[S('SELECT rev FROM overlay_revision WHERE id=1'),...probes]);
    if(checked[0][0].rev!==rev)continue;
    for(const rows of checked.slice(1))for(const r of rows)blocked.add(r.id);
   }
   return old.map((rows,i)=>rows.filter(r=>!blocked.has(r.id)).concat(fresh[i]));
  }
  throw Error('Concurrent native matching batch conflict');
 }
 // Exact primary-key reads can resolve the current physical rows first.
 // The delta batch supplies the linearization point; the immutable base
 // need only be read for the missing, non-deleted keys.
 async pointQuery(t,projection,keys){
  const pk=this.pk(t),fields=projection+','+ident(pk)+' AS "__stage29_key"';
  const distinct=unique(keys.filter(k=>k!==null&&k!==undefined));
  if(!distinct.length)return [];
  const liveQueries=this.keyQueries(t,distinct,fields);
  const deadQueries=APPEND.has(t)?[]:this.keyQueries(t,distinct,ident(pk),tomb(t));
  const parts=await this.read(this.delta,[...liveQueries,...deadQueries]);
  const fresh=parts.slice(0,liveQueries.length).flat();
  const blocked=new Set(fresh.map(r=>r.__stage29_key));
  for(const rows of parts.slice(liveQueries.length))for(const r of rows)blocked.add(this.key(t,r));
  const remaining=distinct.filter(k=>!blocked.has(k));
  const old=(await this.read(this.base,this.keyQueries(t,remaining,fields))).flat();
  return [...fresh,...old].map(({__stage29_key,...r})=>r);
 }
 async query(sql,p=[]){
  if(!/^SELECT\b/i.test(sql)||sql.includes(';'))throw Error('Unsupported native query');
  const join="SELECT p.profile_id,s.last_success_at FROM kufar_profiles p LEFT JOIN kufar_bridge_state s ON s.profile_id=p.profile_id WHERE p.enabled=1 AND p.source='v7_census' ORDER BY p.profile_id";
  if(sql===join){
   const profiles=await this.query("SELECT profile_id FROM kufar_profiles WHERE enabled=1 AND source='v7_census'");
   const states=await this.query("SELECT profile_id,last_success_at FROM kufar_bridge_state");
   const by=new Map(states.map(r=>[r.profile_id,r.last_success_at]));
   return profiles.map(r=>({profile_id:r.profile_id,last_success_at:by.get(r.profile_id)??null})).sort((a,b)=>a.profile_id<b.profile_id?-1:a.profile_id>b.profile_id?1:0);
  }
  const m=sql.match(/^SELECT\s+([\s\S]+?)\s+FROM\s+(\w+)([\s\S]*)$/i);
  if(!m||!this.meta[m[2]]||/\bJOIN\b/i.test(m[3]))throw Error('Unsupported native table');
  const [,projection,t,rest]=m,meta=this.meta[t],pk=this.pk(t);
  if(!meta.base)return (await this.read(this.delta,[S(sql,p)]))[0];
  if(/\b(?:COUNT|SUM|AVG|MIN|MAX)\s*\(/i.test(projection))throw Error('Aggregate not supported by native collector');
  // No projection placeholders, secondary predicates or ordering are
  // accepted by this shortcut. All other queries keep the old merge path.
  if(!projection.includes('?')&&!projection.includes('__stage29_key')&&!/^DISTINCT\b/i.test(projection)){
   const eq=new RegExp('^\\s*WHERE\\s+'+pk+'\\s*=\\s*\\?\\s*
  let suffix=rest,order=null;
  const top=rest.match(/^(.*?)\s+ORDER BY (\w+) DESC LIMIT 1$/is);
  if(top&&APPEND.has(t)){order=top[2];}
  else if(/\b(?:ORDER BY|LIMIT|GROUP BY|UNION)\b/i.test(rest))throw Error('Unsupported native suffix');
  const projected='SELECT '+projection+','+ident(pk)+' AS "__stage29_key"'+(order?','+ident(order)+' AS "__stage29_order"':'')+' FROM '+ident(t)+suffix;
  for(let attempt=0;attempt<3;attempt++){
   const deltaItems=[S('SELECT rev FROM overlay_revision WHERE id=1'),S(projected,p)];
   if(!APPEND.has(t))deltaItems.push(S('SELECT '+ident(pk)+' FROM '+ident(tomb(t))+' LIMIT 513'));
   const [oldParts,parts]=await Promise.all([this.read(this.base,[S(projected,p)]),this.read(this.delta,deltaItems)]);
   const old=oldParts[0],rev=parts[0][0].rev,newRows=parts[1];
   const newKeys=new Set(newRows.map(r=>r.__stage29_key));
   const candidates=old.filter(r=>!newKeys.has(r.__stage29_key));
   const blocked=new Set(newKeys);
   const more=[];
   if(!APPEND.has(t)&&candidates.length){
    const keys=candidates.map(r=>r.__stage29_key),dead=parts[2];
    if(dead.length<=512)for(const r of dead)blocked.add(this.key(t,r));
    else more.push(...this.keyQueries(t,keys,ident(pk),tomb(t)));
    if(rest.trim())more.push(...this.keyQueries(t,keys.filter(k=>!blocked.has(k)),ident(pk)));
   }
   if(more.length){
    const second=await this.read(this.delta,[S('SELECT rev FROM overlay_revision WHERE id=1'),...more]);
    if(second[0][0].rev!==rev)continue;
    for(const rows of second.slice(1))for(const r of rows)blocked.add(this.key(t,r));
   }
   // The delta read (or the final matching-revision probe) is the
   // linearization point. The base is sealed and immutable.
   let out=old.filter(r=>!blocked.has(r.__stage29_key)).concat(newRows);
   if(order)out=out.sort((a,b)=>a.__stage29_order>b.__stage29_order?-1:a.__stage29_order<b.__stage29_order?1:0).slice(0,1);
   return out.map(({__stage29_key,__stage29_order,...r})=>r);
  }
  throw Error('Concurrent native read conflict');
 }
 mutation(item){
  const {sql,params:p}=item;
  if(/^CREATE (?:TABLE|INDEX) IF NOT EXISTS (?:pending_proposals|pending_proposals_version_ad|proposal_applied_versions|kufar_bridge_seen_state)\b/.test(sql))return null;
  let m=sql.match(/^INSERT(?: OR (?:IGNORE|REPLACE))? INTO (\w+)\(([^)]+)\)\s*(VALUES\(|SELECT\s+)/i);
  if(m){
   const t=m[1],meta=this.meta[t],pk=this.pk(t),cols=m[2].split(',').map(x=>x.trim());
   if(!cols.includes(pk)&&meta.seq!==null)return {t,key:null,kind:'append',item};
   const i=cols.indexOf(pk);
   if(i<0)throw Error('Missing native mutation key');
   const vals=sql.slice(m[0].length).split(m[3].toUpperCase().startsWith('VALUES')?')':' WHERE ',1)[0].split(',');
   const v=vals[i].trim();let key;
   if(v==='?')key=p[vals.slice(0,i).filter(x=>x.trim()==='?').length];
   else if(/^'[^']*'$/.test(v))key=v.slice(1,-1);
   else throw Error('Unsupported native insert key');
   return {t,key,kind:'insert',item};
  }
  m=sql.match(/^(UPDATE|DELETE FROM)\s+(\w+)\b/i);
  if(m){
   const t=m[2],pk=this.pk(t),w=new RegExp('\\bWHERE\\s+'+pk+'\\s*=\\s*(\\?|\\x27[^\\x27]*\\x27)','i').exec(sql);
   if(!w)throw Error('Native mutation needs explicit key');
   const key=w[1]==='?'?p[(sql.slice(0,w.index+w[0].lastIndexOf(w[1])).match(/\?/g)||[]).length]:w[1].slice(1,-1);
   return {t,key,kind:m[1].toUpperCase()==='UPDATE'?'update':'delete',item};
  }
  throw Error('Unsupported native mutation');
 }
 async batch(items){
  const changes=items.map(x=>{if(x.stmt.owner!==this)throw Error('Cross-role batch');return this.mutation(x.stmt);}).filter(Boolean);
  if(!changes.length)return [];
  const keyed=new Map();
  for(const c of changes)if(c.key!==null&&this.meta[c.t].base){
   if(!keyed.has(c.t))keyed.set(c.t,new Map());
   if(!keyed.get(c.t).has(c.key))keyed.get(c.t).set(c.key,[]);
   keyed.get(c.t).get(c.key).push(c);
  }
  // One atomic delta read batch, one immutable baseline read batch, then
  // one CAS-guarded mutation transaction. Original guards are installed
  // in the delta before this runtime is permitted to run.
  const probes=[S('SELECT rev FROM overlay_revision WHERE id=1')],descriptors=[null];
  for(const [t,keys] of keyed){
   for(const q of this.keyQueries(t,[...keys.keys()])){probes.push(q);descriptors.push([t,'current']);}
   if(!APPEND.has(t))for(const q of this.keyQueries(t,[...keys.keys()],ident(this.pk(t)),tomb(t))){probes.push(q);descriptors.push([t,'dead']);}
  }
  const r=await this.read(this.delta,probes),rev=r[0][0].rev,live=new Map(),dead=new Map();
  for(const t of keyed.keys()){live.set(t,new Map());dead.set(t,new Set());}
  for(let i=1;i<r.length;i++){
   const [t,kind]=descriptors[i];
   for(const row of r[i])if(kind==='current')live.get(t).set(this.key(t,row),row);else dead.get(t).add(this.key(t,row));
  }
  const bp=[],bt=[];
  for(const [t,keys] of keyed){
   const missing=[...keys.keys()].filter(k=>!live.get(t).has(k)&&!dead.get(t).has(k));
   for(const q of this.keyQueries(t,missing)){bp.push(q);bt.push(t);}
  }
  const old=await this.read(this.base,bp),seeds=new Map();
  for(const t of keyed.keys())seeds.set(t,new Map());
  for(let i=0;i<old.length;i++)for(const row of old[i])seeds.get(bt[i]).set(this.key(bt[i],row),row);
  const write=[S('UPDATE overlay_revision SET rev=?,expected=? WHERE id=1',[rev+1,rev])];
  for(const [t,rows] of seeds)if(!APPEND.has(t))for(const row of rows.values()){
   const cols=this.meta[t].cols;
   write.push(S('INSERT INTO '+ident(t)+'('+cols.map(ident).join(',')+') VALUES('+cols.map(()=>'?').join(',')+')',cols.map(k=>row[k])));
  }
  for(const c of changes){
   if(APPEND.has(c.t)&&c.key!==null&&seeds.get(c.t)?.has(c.key)){
    if(/^INSERT OR IGNORE\b/i.test(c.item.sql))continue;
    throw Error('Existing immutable append key');
   }
   write.push(S(c.item.sql,c.item.params));
  }
  for(const [t,keys] of keyed)if(!APPEND.has(t)){
   const pk=ident(this.pk(t)),exists='EXISTS(SELECT 1 FROM '+ident(t)+' WHERE '+pk+'=?)';
   for(const [k,ops] of keys){
    if(ops.some(x=>x.kind==='delete')&&(live.get(t).has(k)||seeds.get(t).has(k)))
      write.push(S('INSERT OR IGNORE INTO '+ident(tomb(t))+'('+pk+') SELECT ? WHERE NOT '+exists,[k,k]));
    if(dead.get(t).has(k))write.push(S('DELETE FROM '+ident(tomb(t))+' WHERE '+pk+'=? AND '+exists,[k,k]));
   }
   // If the original guard suppressed a mutation of a baseline-only row,
   // remove the temporary seed before commit. No historical duplication.
   for(const row of seeds.get(t).values()){
    const cols=this.meta[t].cols;
    write.push(S('DELETE FROM '+ident(t)+' WHERE '+pk+'=? AND '+cols.map(k=>ident(k)+' IS ?').join(' AND '),[this.key(t,row),...cols.map(k=>row[k])]));
   }
  }
  if(write.length>160)throw Error('Native physical batch bound');
  return this.read(this.delta,write);
 }
}
export function nativeBindings(base,roles,meta,budget=new NativeBudget()){
 return {BIR_DB:new NativeOverlay(base,roles.bir,meta,'bir',budget),ADS_DB:new NativeOverlay(base,roles.ads,meta,'ads',budget),BRIDGE_DB:new NativeOverlay(base,roles.bridge,meta,'bridge',budget),SHARED_DB:new NativeOverlay(base,roles.shared,meta,'shared',budget)};
}
,'i');
   const inKeys=new RegExp('^\\s*WHERE\\s+'+pk+'\\s+IN\\s*\\(([?,\\s]+)\\)\\s*
  let suffix=rest,order=null;
  const top=rest.match(/^(.*?)\s+ORDER BY (\w+) DESC LIMIT 1$/is);
  if(top&&APPEND.has(t)){order=top[2];}
  else if(/\b(?:ORDER BY|LIMIT|GROUP BY|UNION)\b/i.test(rest))throw Error('Unsupported native suffix');
  const projected='SELECT '+projection+','+ident(pk)+' AS "__stage29_key"'+(order?','+ident(order)+' AS "__stage29_order"':'')+' FROM '+ident(t)+suffix;
  for(let attempt=0;attempt<3;attempt++){
   const deltaItems=[S('SELECT rev FROM overlay_revision WHERE id=1'),S(projected,p)];
   if(!APPEND.has(t))deltaItems.push(S('SELECT '+ident(pk)+' FROM '+ident(tomb(t))+' LIMIT 513'));
   const [oldParts,parts]=await Promise.all([this.read(this.base,[S(projected,p)]),this.read(this.delta,deltaItems)]);
   const old=oldParts[0],rev=parts[0][0].rev,newRows=parts[1];
   const newKeys=new Set(newRows.map(r=>r.__stage29_key));
   const candidates=old.filter(r=>!newKeys.has(r.__stage29_key));
   const blocked=new Set(newKeys);
   const more=[];
   if(!APPEND.has(t)&&candidates.length){
    const keys=candidates.map(r=>r.__stage29_key),dead=parts[2];
    if(dead.length<=512)for(const r of dead)blocked.add(this.key(t,r));
    else more.push(...this.keyQueries(t,keys,ident(pk),tomb(t)));
    if(rest.trim())more.push(...this.keyQueries(t,keys.filter(k=>!blocked.has(k)),ident(pk)));
   }
   if(more.length){
    const second=await this.read(this.delta,[S('SELECT rev FROM overlay_revision WHERE id=1'),...more]);
    if(second[0][0].rev!==rev)continue;
    for(const rows of second.slice(1))for(const r of rows)blocked.add(this.key(t,r));
   }
   // The delta read (or the final matching-revision probe) is the
   // linearization point. The base is sealed and immutable.
   let out=old.filter(r=>!blocked.has(r.__stage29_key)).concat(newRows);
   if(order)out=out.sort((a,b)=>a.__stage29_order>b.__stage29_order?-1:a.__stage29_order<b.__stage29_order?1:0).slice(0,1);
   return out.map(({__stage29_key,__stage29_order,...r})=>r);
  }
  throw Error('Concurrent native read conflict');
 }
 mutation(item){
  const {sql,params:p}=item;
  if(/^CREATE (?:TABLE|INDEX) IF NOT EXISTS (?:pending_proposals|pending_proposals_version_ad|proposal_applied_versions|kufar_bridge_seen_state)\b/.test(sql))return null;
  let m=sql.match(/^INSERT(?: OR (?:IGNORE|REPLACE))? INTO (\w+)\(([^)]+)\)\s*(VALUES\(|SELECT\s+)/i);
  if(m){
   const t=m[1],meta=this.meta[t],pk=this.pk(t),cols=m[2].split(',').map(x=>x.trim());
   if(!cols.includes(pk)&&meta.seq!==null)return {t,key:null,kind:'append',item};
   const i=cols.indexOf(pk);
   if(i<0)throw Error('Missing native mutation key');
   const vals=sql.slice(m[0].length).split(m[3].toUpperCase().startsWith('VALUES')?')':' WHERE ',1)[0].split(',');
   const v=vals[i].trim();let key;
   if(v==='?')key=p[vals.slice(0,i).filter(x=>x.trim()==='?').length];
   else if(/^'[^']*'$/.test(v))key=v.slice(1,-1);
   else throw Error('Unsupported native insert key');
   return {t,key,kind:'insert',item};
  }
  m=sql.match(/^(UPDATE|DELETE FROM)\s+(\w+)\b/i);
  if(m){
   const t=m[2],pk=this.pk(t),w=new RegExp('\\bWHERE\\s+'+pk+'\\s*=\\s*(\\?|\\x27[^\\x27]*\\x27)','i').exec(sql);
   if(!w)throw Error('Native mutation needs explicit key');
   const key=w[1]==='?'?p[(sql.slice(0,w.index+w[0].lastIndexOf(w[1])).match(/\?/g)||[]).length]:w[1].slice(1,-1);
   return {t,key,kind:m[1].toUpperCase()==='UPDATE'?'update':'delete',item};
  }
  throw Error('Unsupported native mutation');
 }
 async batch(items){
  const changes=items.map(x=>{if(x.stmt.owner!==this)throw Error('Cross-role batch');return this.mutation(x.stmt);}).filter(Boolean);
  if(!changes.length)return [];
  const keyed=new Map();
  for(const c of changes)if(c.key!==null&&this.meta[c.t].base){
   if(!keyed.has(c.t))keyed.set(c.t,new Map());
   if(!keyed.get(c.t).has(c.key))keyed.get(c.t).set(c.key,[]);
   keyed.get(c.t).get(c.key).push(c);
  }
  // One atomic delta read batch, one immutable baseline read batch, then
  // one CAS-guarded mutation transaction. Original guards are installed
  // in the delta before this runtime is permitted to run.
  const probes=[S('SELECT rev FROM overlay_revision WHERE id=1')],descriptors=[null];
  for(const [t,keys] of keyed){
   for(const q of this.keyQueries(t,[...keys.keys()])){probes.push(q);descriptors.push([t,'current']);}
   if(!APPEND.has(t))for(const q of this.keyQueries(t,[...keys.keys()],ident(this.pk(t)),tomb(t))){probes.push(q);descriptors.push([t,'dead']);}
  }
  const r=await this.read(this.delta,probes),rev=r[0][0].rev,live=new Map(),dead=new Map();
  for(const t of keyed.keys()){live.set(t,new Map());dead.set(t,new Set());}
  for(let i=1;i<r.length;i++){
   const [t,kind]=descriptors[i];
   for(const row of r[i])if(kind==='current')live.get(t).set(this.key(t,row),row);else dead.get(t).add(this.key(t,row));
  }
  const bp=[],bt=[];
  for(const [t,keys] of keyed){
   const missing=[...keys.keys()].filter(k=>!live.get(t).has(k)&&!dead.get(t).has(k));
   for(const q of this.keyQueries(t,missing)){bp.push(q);bt.push(t);}
  }
  const old=await this.read(this.base,bp),seeds=new Map();
  for(const t of keyed.keys())seeds.set(t,new Map());
  for(let i=0;i<old.length;i++)for(const row of old[i])seeds.get(bt[i]).set(this.key(bt[i],row),row);
  const write=[S('UPDATE overlay_revision SET rev=?,expected=? WHERE id=1',[rev+1,rev])];
  for(const [t,rows] of seeds)if(!APPEND.has(t))for(const row of rows.values()){
   const cols=this.meta[t].cols;
   write.push(S('INSERT INTO '+ident(t)+'('+cols.map(ident).join(',')+') VALUES('+cols.map(()=>'?').join(',')+')',cols.map(k=>row[k])));
  }
  for(const c of changes){
   if(APPEND.has(c.t)&&c.key!==null&&seeds.get(c.t)?.has(c.key)){
    if(/^INSERT OR IGNORE\b/i.test(c.item.sql))continue;
    throw Error('Existing immutable append key');
   }
   write.push(S(c.item.sql,c.item.params));
  }
  for(const [t,keys] of keyed)if(!APPEND.has(t)){
   const pk=ident(this.pk(t)),exists='EXISTS(SELECT 1 FROM '+ident(t)+' WHERE '+pk+'=?)';
   for(const [k,ops] of keys){
    if(ops.some(x=>x.kind==='delete')&&(live.get(t).has(k)||seeds.get(t).has(k)))
      write.push(S('INSERT OR IGNORE INTO '+ident(tomb(t))+'('+pk+') SELECT ? WHERE NOT '+exists,[k,k]));
    if(dead.get(t).has(k))write.push(S('DELETE FROM '+ident(tomb(t))+' WHERE '+pk+'=? AND '+exists,[k,k]));
   }
   // If the original guard suppressed a mutation of a baseline-only row,
   // remove the temporary seed before commit. No historical duplication.
   for(const row of seeds.get(t).values()){
    const cols=this.meta[t].cols;
    write.push(S('DELETE FROM '+ident(t)+' WHERE '+pk+'=? AND '+cols.map(k=>ident(k)+' IS ?').join(' AND '),[this.key(t,row),...cols.map(k=>row[k])]));
   }
  }
  if(write.length>160)throw Error('Native physical batch bound');
  return this.read(this.delta,write);
 }
}
export function nativeBindings(base,roles,meta,budget=new NativeBudget()){
 return {BIR_DB:new NativeOverlay(base,roles.bir,meta,'bir',budget),ADS_DB:new NativeOverlay(base,roles.ads,meta,'ads',budget),BRIDGE_DB:new NativeOverlay(base,roles.bridge,meta,'bridge',budget),SHARED_DB:new NativeOverlay(base,roles.shared,meta,'shared',budget)};
}
,'i');
   if(eq.test(rest)&&p.length===1)return this.pointQuery(t,projection,p);
   const pts=rest.match(inKeys);
   if(pts&&pts[1].split(',').every(x=>x.trim()==='?')&&pts[1].split(',').length===p.length)return this.pointQuery(t,projection,p);
  }
  let suffix=rest,order=null;
  const top=rest.match(/^(.*?)\s+ORDER BY (\w+) DESC LIMIT 1$/is);
  if(top&&APPEND.has(t)){order=top[2];}
  else if(/\b(?:ORDER BY|LIMIT|GROUP BY|UNION)\b/i.test(rest))throw Error('Unsupported native suffix');
  const projected='SELECT '+projection+','+ident(pk)+' AS "__stage29_key"'+(order?','+ident(order)+' AS "__stage29_order"':'')+' FROM '+ident(t)+suffix;
  for(let attempt=0;attempt<3;attempt++){
   const deltaItems=[S('SELECT rev FROM overlay_revision WHERE id=1'),S(projected,p)];
   if(!APPEND.has(t))deltaItems.push(S('SELECT '+ident(pk)+' FROM '+ident(tomb(t))+' LIMIT 513'));
   const [oldParts,parts]=await Promise.all([this.read(this.base,[S(projected,p)]),this.read(this.delta,deltaItems)]);
   const old=oldParts[0],rev=parts[0][0].rev,newRows=parts[1];
   const newKeys=new Set(newRows.map(r=>r.__stage29_key));
   const candidates=old.filter(r=>!newKeys.has(r.__stage29_key));
   const blocked=new Set(newKeys);
   const more=[];
   if(!APPEND.has(t)&&candidates.length){
    const keys=candidates.map(r=>r.__stage29_key),dead=parts[2];
    if(dead.length<=512)for(const r of dead)blocked.add(this.key(t,r));
    else more.push(...this.keyQueries(t,keys,ident(pk),tomb(t)));
    if(rest.trim())more.push(...this.keyQueries(t,keys.filter(k=>!blocked.has(k)),ident(pk)));
   }
   if(more.length){
    const second=await this.read(this.delta,[S('SELECT rev FROM overlay_revision WHERE id=1'),...more]);
    if(second[0][0].rev!==rev)continue;
    for(const rows of second.slice(1))for(const r of rows)blocked.add(this.key(t,r));
   }
   // The delta read (or the final matching-revision probe) is the
   // linearization point. The base is sealed and immutable.
   let out=old.filter(r=>!blocked.has(r.__stage29_key)).concat(newRows);
   if(order)out=out.sort((a,b)=>a.__stage29_order>b.__stage29_order?-1:a.__stage29_order<b.__stage29_order?1:0).slice(0,1);
   return out.map(({__stage29_key,__stage29_order,...r})=>r);
  }
  throw Error('Concurrent native read conflict');
 }
 mutation(item){
  const {sql,params:p}=item;
  if(/^CREATE (?:TABLE|INDEX) IF NOT EXISTS (?:pending_proposals|pending_proposals_version_ad|proposal_applied_versions|kufar_bridge_seen_state)\b/.test(sql))return null;
  let m=sql.match(/^INSERT(?: OR (?:IGNORE|REPLACE))? INTO (\w+)\(([^)]+)\)\s*(VALUES\(|SELECT\s+)/i);
  if(m){
   const t=m[1],meta=this.meta[t],pk=this.pk(t),cols=m[2].split(',').map(x=>x.trim());
   if(!cols.includes(pk)&&meta.seq!==null)return {t,key:null,kind:'append',item};
   const i=cols.indexOf(pk);
   if(i<0)throw Error('Missing native mutation key');
   const vals=sql.slice(m[0].length).split(m[3].toUpperCase().startsWith('VALUES')?')':' WHERE ',1)[0].split(',');
   const v=vals[i].trim();let key;
   if(v==='?')key=p[vals.slice(0,i).filter(x=>x.trim()==='?').length];
   else if(/^'[^']*'$/.test(v))key=v.slice(1,-1);
   else throw Error('Unsupported native insert key');
   return {t,key,kind:'insert',item};
  }
  m=sql.match(/^(UPDATE|DELETE FROM)\s+(\w+)\b/i);
  if(m){
   const t=m[2],pk=this.pk(t),w=new RegExp('\\bWHERE\\s+'+pk+'\\s*=\\s*(\\?|\\x27[^\\x27]*\\x27)','i').exec(sql);
   if(!w)throw Error('Native mutation needs explicit key');
   const key=w[1]==='?'?p[(sql.slice(0,w.index+w[0].lastIndexOf(w[1])).match(/\?/g)||[]).length]:w[1].slice(1,-1);
   return {t,key,kind:m[1].toUpperCase()==='UPDATE'?'update':'delete',item};
  }
  throw Error('Unsupported native mutation');
 }
 async batch(items){
  const changes=items.map(x=>{if(x.stmt.owner!==this)throw Error('Cross-role batch');return this.mutation(x.stmt);}).filter(Boolean);
  if(!changes.length)return [];
  const keyed=new Map();
  for(const c of changes)if(c.key!==null&&this.meta[c.t].base){
   if(!keyed.has(c.t))keyed.set(c.t,new Map());
   if(!keyed.get(c.t).has(c.key))keyed.get(c.t).set(c.key,[]);
   keyed.get(c.t).get(c.key).push(c);
  }
  // One atomic delta read batch, one immutable baseline read batch, then
  // one CAS-guarded mutation transaction. Original guards are installed
  // in the delta before this runtime is permitted to run.
  const probes=[S('SELECT rev FROM overlay_revision WHERE id=1')],descriptors=[null];
  for(const [t,keys] of keyed){
   for(const q of this.keyQueries(t,[...keys.keys()])){probes.push(q);descriptors.push([t,'current']);}
   if(!APPEND.has(t))for(const q of this.keyQueries(t,[...keys.keys()],ident(this.pk(t)),tomb(t))){probes.push(q);descriptors.push([t,'dead']);}
  }
  const r=await this.read(this.delta,probes),rev=r[0][0].rev,live=new Map(),dead=new Map();
  for(const t of keyed.keys()){live.set(t,new Map());dead.set(t,new Set());}
  for(let i=1;i<r.length;i++){
   const [t,kind]=descriptors[i];
   for(const row of r[i])if(kind==='current')live.get(t).set(this.key(t,row),row);else dead.get(t).add(this.key(t,row));
  }
  const bp=[],bt=[];
  for(const [t,keys] of keyed){
   const missing=[...keys.keys()].filter(k=>!live.get(t).has(k)&&!dead.get(t).has(k));
   for(const q of this.keyQueries(t,missing)){bp.push(q);bt.push(t);}
  }
  const old=await this.read(this.base,bp),seeds=new Map();
  for(const t of keyed.keys())seeds.set(t,new Map());
  for(let i=0;i<old.length;i++)for(const row of old[i])seeds.get(bt[i]).set(this.key(bt[i],row),row);
  const write=[S('UPDATE overlay_revision SET rev=?,expected=? WHERE id=1',[rev+1,rev])];
  for(const [t,rows] of seeds)if(!APPEND.has(t))for(const row of rows.values()){
   const cols=this.meta[t].cols;
   write.push(S('INSERT INTO '+ident(t)+'('+cols.map(ident).join(',')+') VALUES('+cols.map(()=>'?').join(',')+')',cols.map(k=>row[k])));
  }
  for(const c of changes){
   if(APPEND.has(c.t)&&c.key!==null&&seeds.get(c.t)?.has(c.key)){
    if(/^INSERT OR IGNORE\b/i.test(c.item.sql))continue;
    throw Error('Existing immutable append key');
   }
   write.push(S(c.item.sql,c.item.params));
  }
  for(const [t,keys] of keyed)if(!APPEND.has(t)){
   const pk=ident(this.pk(t)),exists='EXISTS(SELECT 1 FROM '+ident(t)+' WHERE '+pk+'=?)';
   for(const [k,ops] of keys){
    if(ops.some(x=>x.kind==='delete')&&(live.get(t).has(k)||seeds.get(t).has(k)))
      write.push(S('INSERT OR IGNORE INTO '+ident(tomb(t))+'('+pk+') SELECT ? WHERE NOT '+exists,[k,k]));
    if(dead.get(t).has(k))write.push(S('DELETE FROM '+ident(tomb(t))+' WHERE '+pk+'=? AND '+exists,[k,k]));
   }
   // If the original guard suppressed a mutation of a baseline-only row,
   // remove the temporary seed before commit. No historical duplication.
   for(const row of seeds.get(t).values()){
    const cols=this.meta[t].cols;
    write.push(S('DELETE FROM '+ident(t)+' WHERE '+pk+'=? AND '+cols.map(k=>ident(k)+' IS ?').join(' AND '),[this.key(t,row),...cols.map(k=>row[k])]));
   }
  }
  if(write.length>160)throw Error('Native physical batch bound');
  return this.read(this.delta,write);
 }
}
export function nativeBindings(base,roles,meta,budget=new NativeBudget()){
 return {BIR_DB:new NativeOverlay(base,roles.bir,meta,'bir',budget),ADS_DB:new NativeOverlay(base,roles.ads,meta,'ads',budget),BRIDGE_DB:new NativeOverlay(base,roles.bridge,meta,'bridge',budget),SHARED_DB:new NativeOverlay(base,roles.shared,meta,'shared',budget)};
}
