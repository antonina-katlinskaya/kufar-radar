// Shadow integration only: do not bind to production before repository-wide audit.
// Immutable gzip blocks contain [original_rowid, profile_id, account_id, company,
// contact_names, profile_url, source, enabled, first_seen, last_seen].
const fields=['profile_id','account_id','company','contact_names','profile_url','source','enabled','first_seen','last_seen'];
const prefix='account:';
const maxCompressed=40000,maxRaw=2_000_000,maxRows=128;
const placeholders=n=>Array(n).fill('?').join(',');
const hex=bytes=>Array.from(bytes,x=>x.toString(16).padStart(2,'0')).join('');
function check(ok,message){if(!ok)throw Error('Profile archive: '+message);}
async function decodeBlock(block){
  const packed=new Uint8Array(block.payload);
  check(packed.length>0&&packed.length<=maxCompressed,'invalid compressed size');
  check(Number.isInteger(block.row_count)&&block.row_count>0&&block.row_count<=maxRows,'invalid block count');
  const reader=new Blob([packed]).stream().pipeThrough(new DecompressionStream('gzip')).getReader();
  const chunks=[];let length=0;
  for(;;){const {done,value}=await reader.read();if(done)break;length+=value.length;if(length>maxRaw){await reader.cancel();throw Error('Profile archive: inflated payload limit');}chunks.push(value);}
  const raw=new Uint8Array(length);let offset=0;for(const c of chunks){raw.set(c,offset);offset+=c.length;}
  check(hex(new Uint8Array(await crypto.subtle.digest('SHA-256',raw)))===block.sha256,'checksum mismatch');
  const rows=JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(raw));
  check(Array.isArray(rows)&&rows.length===block.row_count,'row count mismatch');
  for(const r of rows)check(Array.isArray(r)&&r.length===10&&Number.isSafeInteger(r[0])&&typeof r[1]==='string'&&typeof r[2]==='string'&&r[1]===prefix+r[2]&&r[6]==='market_discovery'&&Number.isInteger(r[7])&&typeof r[8]==='string'&&[r[3],r[4],r[5],r[9]].every(x=>x===null||typeof x==='string'),'invalid profile row');
  return rows;
}
// Grouped archive: membership is a checksum-protected filter only, never an ID.
// Payload is fetched/decompressed only after a fingerprint hit; exact account
// comparison handles collisions. Existing direct blocks remain supported.
async function bucketFingerprint(account){
  const bytes=new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(account)));
  return {bucket:(bytes[0]<<4)|(bytes[1]>>4),tag:hex(bytes.slice(0,8))};
}
async function bucketProfiles(db,accounts){
  const result=new Map();
  if(!accounts.length)return result;
  const exists=await db.prepare("SELECT name FROM sqlite_schema WHERE name='compact_profile_buckets'").bind().first();
  if(!exists)return result;
  const hashes=new Map(),wanted=new Map();
  for(const a of accounts){const h=await bucketFingerprint(a);hashes.set(a,h);if(!wanted.has(h.bucket))wanted.set(h.bucket,[]);wanted.get(h.bucket).push(a);}
  const buckets=[...wanted.keys()];
  for(let i=0;i<buckets.length;i+=90){
    const page=buckets.slice(i,i+90);
    const metadata=(await db.prepare('SELECT bucket_id,block_number,membership,membership_sha256,sha256,row_count FROM compact_profile_buckets WHERE bucket_id IN ('+placeholders(page.length)+')').bind(...page).all()).results;
    for(const item of metadata){
      check(wanted.has(item.bucket_id)&&Number.isInteger(item.block_number)&&item.block_number>=0&&Number.isInteger(item.row_count)&&item.row_count>0&&item.row_count<=maxRows,'invalid bucket metadata');
      const member=new Uint8Array(item.membership);
      check(member.length===item.row_count*8,'invalid bucket membership length');
      check(hex(new Uint8Array(await crypto.subtle.digest('SHA-256',member)))===item.membership_sha256,'membership checksum mismatch');
      const tags=new Set();for(let j=0;j<member.length;j+=8)tags.add(hex(member.slice(j,j+8)));
      const candidates=wanted.get(item.bucket_id).filter(a=>tags.has(hashes.get(a).tag));
      if(!candidates.length)continue;
      const block=await db.prepare('SELECT payload,sha256,row_count,membership_sha256 FROM compact_profile_buckets WHERE bucket_id=? AND block_number=?').bind(item.bucket_id,item.block_number).first();
      check(block&&block.sha256===item.sha256&&block.row_count===item.row_count&&block.membership_sha256===item.membership_sha256,'bucket changed during lookup');
      const rows=await decodeBlock(block);
      for(const a of candidates){
        const matched=rows.filter(r=>r[2]===a);
        check(matched.length<=1,'duplicate account in bucket');
        if(!matched.length)continue; // fingerprint collision, not an identity match
        const row=matched[0];check(!result.has(row[1]),'duplicate bucket identity');
        result.set(row[1],{row,bucketId:item.bucket_id,blockNumber:item.block_number,sha256:item.sha256,membershipSha256:item.membership_sha256,kind:'bucket'});
      }
    }
  }
  return result;
}
// Request-local block cache; no writes on lookup, no unbounded SQL variables.
export async function archivedProfiles(db,ids){
  const accounts=[...new Set(ids.filter(x=>typeof x==='string'&&x.startsWith(prefix)).map(x=>x.slice(prefix.length)))];
  const lookup=[];
  for(let i=0;i<accounts.length;i+=90){
    const page=accounts.slice(i,i+90);
    const result=await db.prepare('SELECT account_id,block_id,slot FROM compact_profile_lookup WHERE account_id IN ('+placeholders(page.length)+')').bind(...page).all();
    lookup.push(...result.results);
  }
  const cache=new Map(),out=new Map();
  for(const item of lookup){
    check(accounts.includes(item.account_id)&&Number.isSafeInteger(item.block_id)&&Number.isInteger(item.slot)&&item.slot>=0,'invalid lookup');
    if(!cache.has(item.block_id)){
      const block=await db.prepare('SELECT payload,sha256,row_count FROM compact_profile_blocks WHERE block_id=?').bind(item.block_id).first();
      check(block,'missing block');cache.set(item.block_id,await decodeBlock(block));
    }
    const row=cache.get(item.block_id)[item.slot];
    check(row&&row[2]===item.account_id&&row[1]===prefix+item.account_id,'lookup identity mismatch');
    check(!out.has(row[1]),'duplicate lookup');
    out.set(row[1],{row,blockId:item.block_id,slot:item.slot});
  }
  const grouped=await bucketProfiles(db,accounts.filter(a=>!out.has(prefix+a)));
  for(const [id,entry] of grouped)out.set(id,entry);
  return out;
}
// Direct archive: two statements; grouped archive: one statement. Must run in the same db.batch as the linked ad.
// Omit original SQLite rowid on live insert: it is retained in immutable block,
// while logical IDs and all nine original fields are preserved without collision.
export function linkedArchivedProfile(db,entry,adId,profile){
  const row=entry.row;
  check(row[1]===profile&&profile===prefix+row[2],'wrong requested profile');
  const values=row.slice(1);
  if(entry.kind==='bucket'){
    const insert=db.prepare('INSERT INTO kufar_profiles('+fields.join(',')+') SELECT '+placeholders(5)+',CASE WHEN EXISTS(SELECT 1 FROM kufar_profiles WHERE profile_id=? AND account_id IS NOT ?) OR (NOT EXISTS(SELECT 1 FROM kufar_profiles WHERE profile_id=? AND account_id IS ?) AND NOT EXISTS(SELECT 1 FROM compact_profile_buckets WHERE bucket_id=? AND block_number=? AND sha256=? AND membership_sha256=?)) THEN NULL ELSE ? END,?,?,? WHERE EXISTS(SELECT 1 FROM kufar_ads_live WHERE ad_id=? AND profile_id=?) ON CONFLICT(profile_id) DO NOTHING')
      .bind(...values.slice(0,5),profile,row[2],profile,row[2],entry.bucketId,entry.blockNumber,entry.sha256,entry.membershipSha256,...values.slice(5),adId,profile);
    // Keep immutable bucket and membership unchanged; hot lookup takes priority.
    return [insert];
  }
  // Invalidated lookup / mismatched hot owner must abort rather than silently
  // commit an ad with no materialized profile. source is NOT NULL in the real schema.
  const insert=db.prepare('INSERT INTO kufar_profiles('+fields.join(',')+') SELECT '+placeholders(5)+',CASE WHEN EXISTS(SELECT 1 FROM kufar_profiles WHERE profile_id=? AND account_id IS NOT ?) OR (NOT EXISTS(SELECT 1 FROM kufar_profiles WHERE profile_id=? AND account_id IS ?) AND NOT EXISTS(SELECT 1 FROM compact_profile_lookup WHERE account_id=? AND block_id=? AND slot=?)) THEN NULL ELSE ? END,?,?,? WHERE EXISTS(SELECT 1 FROM kufar_ads_live WHERE ad_id=? AND profile_id=?) ON CONFLICT(profile_id) DO NOTHING')
    .bind(...values.slice(0,5),profile,row[2],profile,row[2],row[2],entry.blockId,entry.slot,...values.slice(5),adId,profile);
  // Only retire lookup when the original fields were restored exactly. The
  // immutable block is never deleted. A conflicting account aborts the batch.
  const retire=db.prepare('DELETE FROM compact_profile_lookup WHERE account_id=? AND block_id=? AND slot=? AND EXISTS(SELECT 1 FROM kufar_ads_live WHERE ad_id=? AND profile_id=?) AND EXISTS(SELECT 1 FROM kufar_profiles WHERE '+fields.map(f=>f+' IS ?').join(' AND ')+')')
    .bind(row[2],entry.blockId,entry.slot,adId,profile,...values);
  return [insert,retire];
}
