// Isolated archive-first rehearsal. No production binding or trigger.
// An archive pointer may be returned only after exact archive readback and
// an independently downloaded, decrypted and verified permanent packet.
// The transport and permanent-packet adapter must be supplied by the caller.
import {packRaw} from '../../cloudflare-bridge/worker.mjs';
const enc=new TextEncoder();
const bytes=s=>enc.encode(s).length;
const sha=async data=>Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',typeof data==='string'?enc.encode(data):data)),b=>b.toString(16).padStart(2,'0')).join('');
const MAX_ROWS=200, MAX_BYTES=1_000_000, ROLLOVER=440_000_000;
const FIRST_ID='fdb1168b-6b59-4c78-8986-8b1b68c36929';
function require(ok,msg){if(!ok)throw Error(msg);}
function projection(raw){
 const obj=JSON.parse(raw);
 require(obj&&typeof obj==='object'&&!Array.isArray(obj)&&!('_radar_raw_ref'in obj)&&!('_radar_return_sha256'in obj)&&!('_radar_raw_v'in obj),'EXPECTED_FRESH_SOURCE_JSON');
 const out={};
 for(const k of ['category','account_id','account_parameters'])if(Object.hasOwn(obj,k))out[k]=obj[k];
 if(Object.hasOwn(obj,'ad_parameters'))out.ad_parameters=(obj.ad_parameters||[]).filter(x=>x&&['category','year_built'].includes(x.p));
 return out;
}
export async function prepare(rows,archive,now=new Date().toISOString()){
 require(Array.isArray(rows)&&rows.length>0&&rows.length<=MAX_ROWS,'BATCH_LIMIT');
 require(/^bir-raw-history-(0[1-9]|10)$/.test(archive),'ARCHIVE_NAME');
 require(Number.isFinite(Date.parse(now)),'TIME_INVALID');
 const ids=new Set(), entries=[], unique=new Map();
 for(const row of rows){
  require(typeof row.ad_id==='string'&&row.ad_id.length>0&&!ids.has(row.ad_id)&&typeof row.raw==='string','ROW_ID_OR_RAW');
  ids.add(row.ad_id);
  const proj=projection(row.raw), payload=await packRaw(row.raw), hash=await sha(payload);
  if(unique.has(hash))require(unique.get(hash)===payload,'DIGEST_COLLISION');
  unique.set(hash,payload);
  entries.push({ad_id:row.ad_id,observed_at:row.observed_at||now,sha256:hash,payload,projection:proj});
 }
 const total=[...unique.values()].reduce((n,p)=>n+bytes(p),0);
 require(total<=MAX_BYTES,'PAYLOAD_BYTE_LIMIT');
 return {packet:{v:1,archive,created:now,entries},unique,total};
}
export function admit(plan,gate,now=Date.now()){
 require(gate&&Number.isFinite(gate.checkedAt)&&now>=gate.checkedAt&&now-gate.checkedAt<=60_000,'STALE_CAPACITY_OR_QUOTA');
 require(gate.archiveName===plan.packet.archive&&typeof gate.archiveId==='string'&&gate.archiveId!==gate.mainId&&gate.mainId==='d8dd0219-8070-4f48-980d-312eba26209e','ARCHIVE_IDENTITY');
 if(gate.archiveName==='bir-raw-history-01')require(gate.archiveId===FIRST_ID,'FIRST_SHARD_IDENTITY');
 const nums=['archiveBytes','accountBytes','accountReads','accountWrites','dbCount'];
 require(nums.every(k=>Number.isSafeInteger(gate[k])&&gate[k]>=0),'UNKNOWN_USAGE');
 require(gate.dbCount<=9&&gate.archiveBytes+Math.max(2_000_000,4*plan.total)<=ROLLOVER&&gate.accountBytes+Math.max(2_000_000,4*plan.total)<5_000_000_000,'CAPACITY_GATE');
 // Conservative per-batch allowance; operational headroom is shared account-wide.
 require(gate.accountReads+500_000+10_000<=5_000_000&&gate.accountWrites+15_000+5_000<=100_000,'QUOTA_GATE');
}
export async function archiveFirst({rows,archive,db,gate,permanentPacket,now=new Date().toISOString(),clock=Date.now}){
 const plan=await prepare(rows,archive,now);admit(plan,gate,clock());
 require(db&&typeof db.batch==='function'&&typeof db.prepare==='function'&&typeof permanentPacket==='function','TRANSPORT_OR_BACKUP_MISSING');
 const items=[...plan.unique], counters={reads:0,writes:0};
 function meter(res){
  require(res?.success===true&&Number.isSafeInteger(res.meta?.rows_read)&&Number.isSafeInteger(res.meta?.rows_written)&&res.meta.rows_read>=0&&res.meta.rows_written>=0,'D1_META_MISSING');
  counters.reads+=res.meta.rows_read;counters.writes+=res.meta.rows_written;
  require(counters.reads<=10_000&&counters.writes<=5_000,'D1_BUDGET');
 }
 // The archive table must already exist. No schema creation, source mutations or retries.
 for(let i=0;i<items.length;i+=10){
  const part=items.slice(i,i+10);
  const result=await db.batch(part.map(([h,p])=>db.prepare('INSERT OR IGNORE INTO raw_payloads(sha256,payload,payload_bytes,created_at) VALUES(?,?,?,?)').bind(h,p,bytes(p),now)));
  require(Array.isArray(result)&&result.length===part.length,'ARCHIVE_BATCH_RESULT');
  result.forEach(meter);
 }
 for(let i=0;i<items.length;i+=40){
  const part=items.slice(i,i+40), expected=new Map(part);
  const result=await db.prepare('SELECT sha256,payload,payload_bytes FROM raw_payloads WHERE sha256 IN ('+part.map(()=>'?').join(',')+')').bind(...part.map(x=>x[0])).all();
  meter(result);require(Array.isArray(result.results)&&result.results.length===part.length,'ARCHIVE_READBACK_COUNT');
  for(const r of result.results){
   require(expected.has(r.sha256)&&r.payload===expected.get(r.sha256)&&r.payload_bytes===bytes(r.payload)&&await sha(r.payload)===r.sha256,'ARCHIVE_READBACK_MISMATCH');
   expected.delete(r.sha256);
  }
  require(expected.size===0,'ARCHIVE_READBACK_MISSING');
 }
 // Adapter must encrypt, upload, download, authenticate/decrypt and verify the exact packet.
 // Independently returned ciphertext is also compared here. No pointer without this receipt.
 const proof=await permanentPacket(plan.packet);
 require(proof&&proof.ciphertext instanceof Uint8Array&&proof.downloaded instanceof Uint8Array&&proof.ciphertext.length>=32&&proof.ciphertext.length===proof.downloaded.length,'PERMANENT_PACKET_MISSING');
 const packetHash=await sha(proof.ciphertext);
 require(packetHash===await sha(proof.downloaded)&&JSON.stringify(proof.decoded)===JSON.stringify(plan.packet),'PERMANENT_PACKET_MISMATCH');
 require(/^bir-payload-\d{4}-\d{2}$/.test(proof.release)&&/^payload-\d{8}T\d{6}Z-[a-f0-9]{16}\.enc$/.test(proof.asset)&&proof.asset.endsWith('-'+packetHash.slice(0,16)+'.enc'),'PERMANENT_RECEIPT_INVALID');
 const pointers=new Map();
 for(const e of plan.packet.entries){
  const ref=JSON.stringify({_radar_raw_ref:{v:1,archive,sha256:e.sha256,release:proof.release,asset:proof.asset,packet_sha256:packetHash},...e.projection});
  require(bytes(ref)<bytes(e.payload),'POINTER_NOT_SMALLER');
  pointers.set(e.ad_id,ref);
 }
 return {pointers,archiveReads:counters.reads,archiveWrites:counters.writes,payloadBytes:plan.total,sourceWrites:0};
}
// Primary writer receives references only on full success. It remains responsible
// for exact-row compare-and-swap / transactional event+profile writes and cursor safety.
export async function commitVerifiedBatch(options,commitMain){
 require(typeof commitMain==='function','MAIN_WRITER_MISSING');
 const result=await archiveFirst(options);
 await commitMain(result.pointers);
 return result;
}
