import test from 'node:test';
import assert from 'node:assert/strict';
import {DatabaseSync} from 'node:sqlite';
import {createHash,randomBytes,createCipheriv,createDecipheriv} from 'node:crypto';
import {gunzipSync} from 'node:zlib';
import {archiveFirst,prepare,commitVerifiedBatch} from './archive-first.mjs';
const now='2026-12-16T16:00:00Z',t=Date.parse(now),archive='bir-raw-history-01';
const gate={checkedAt:t,archiveName:archive,archiveId:'fdb1168b-6b59-4c78-8986-8b1b68c36929',mainId:'d8dd0219-8070-4f48-980d-312eba26209e',archiveBytes:23_285_760,accountBytes:944_095_232,accountReads:2_896_644,accountWrites:55_082,dbCount:5};
const source=JSON.stringify({category:1010,account_id:'synthetic',account_parameters:[{p:'contact_person',v:'Тест'}],ad_parameters:[{p:'year_built',v:[2027]},{p:'size',v:42.5}],description:Array.from({length:700},(_,i)=>'тест '+createHash('sha256').update(String(i)).digest('hex').slice(0,12)).join(' ')});
const rows=[{ad_id:'test-a',raw:source},{ad_id:'test-b',raw:source}];
function fixture(){
 const sql=new DatabaseSync(':memory:');
 sql.exec('CREATE TABLE raw_payloads(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL) WITHOUT ROWID');
 const db={prepare(query){return {bind(...params){return {query,params,async all(){const results=sql.prepare(query).all(...params);return {success:true,results,meta:{rows_read:results.length,rows_written:0}};}};}}},async batch(stmts){sql.exec('BEGIN');try{const r=stmts.map(s=>({success:true,meta:{rows_read:1,rows_written:Number(sql.prepare(s.query).run(...s.params).changes)}}));sql.exec('COMMIT');return r;}catch(e){sql.exec('ROLLBACK');throw e;}}};
 return {sql,db,opts:{rows,archive,db,gate,now,clock:()=>t,permanentPacket:receipt}};
}
// Synthetic independent encrypted readback. No real GitHub or Cloudflare access.
async function receipt(packet){
 const key=randomBytes(32),iv=randomBytes(12),cipher=createCipheriv('aes-256-gcm',key,iv);
 const ciphertext=Buffer.concat([iv,cipher.update(JSON.stringify(packet),'utf8'),cipher.final(),cipher.getAuthTag()]);
 const downloaded=Buffer.from(ciphertext);
 const d=createDecipheriv('aes-256-gcm',key,downloaded.subarray(0,12));d.setAuthTag(downloaded.subarray(-16));
 const decoded=JSON.parse(Buffer.concat([d.update(downloaded.subarray(12,-16)),d.final()]).toString('utf8'));
 const hash=createHash('sha256').update(ciphertext).digest('hex');
 return {ciphertext,downloaded,decoded,release:'bir-payload-2026-12',asset:'payload-20261216T160000Z-'+hash.slice(0,16)+'.enc'};
}
test('archive-first saves byte-exact original; duplicate payload dedup; pointer and projection remain compatible',async()=>{
 const {sql,opts}=fixture();try{
 const out=await archiveFirst(opts);assert.equal(out.pointers.size,2);assert.equal(out.sourceWrites,0);
 const p=JSON.parse(out.pointers.get('test-a'));assert.equal(p._radar_raw_ref.v,1);assert.equal(p.account_id,'synthetic');assert.equal(p.ad_parameters[0].p,'year_built');
 const row=sql.prepare('SELECT * FROM raw_payloads WHERE sha256=?').get(p._radar_raw_ref.sha256);const packed=JSON.parse(row.payload);
 const restored=packed._radar_raw_v===1?gunzipSync(Buffer.from(packed._radar_raw_gzip,'base64')).toString('utf8'):row.payload;
 assert.equal(restored,source);assert.equal(sql.prepare('SELECT COUNT(*) n FROM raw_payloads').get().n,1);
 assert.equal((await archiveFirst(opts)).archiveWrites,0);
 }finally{sql.close();}
});
test('main writer cannot run when independent backup fails or is corrupt',async()=>{
 const {sql,opts}=fixture();let calls=0;try{
 for(const f of [async()=>{throw Error('backup unavailable')},async p=>{const r=await receipt(p);r.downloaded[0]^=1;return r},async p=>{const r=await receipt(p);r.decoded.entries[0].payload+=' ';return r}]){
  await assert.rejects(()=>commitVerifiedBatch({...opts,permanentPacket:f},async()=>{calls++}));
 }
 assert.equal(calls,0);await commitVerifiedBatch(opts,async m=>{calls++;assert.equal(m.size,2)});assert.equal(calls,1);
 }finally{sql.close();}
});
test('archive conflict or missing readback blocks independent backup and main writer',async()=>{
 const {sql,opts}=fixture();let calls=0;try{
 const p=await prepare(rows,archive,now),h=p.packet.entries[0].sha256;
 sql.prepare('INSERT INTO raw_payloads VALUES(?,?,?,?)').run(h,'bad',3,now);
 await assert.rejects(()=>commitVerifiedBatch({...opts,permanentPacket:async()=>{calls++;throw Error('should not run')}},async()=>{calls++}),/ARCHIVE_READBACK_MISMATCH/);
 assert.equal(calls,0);
 }finally{sql.close();}
});
test('stale metadata, incorrect identity, insufficient quota or capacity fail before archive writes',async()=>{
 const {sql,opts}=fixture();try{
 for(const g of [{...gate,checkedAt:t-60_001},{...gate,archiveId:'wrong'},{...gate,accountReads:4_500_000},{...gate,accountWrites:90_000},{...gate,archiveBytes:439_000_000},{...gate,dbCount:10}]){
  await assert.rejects(()=>archiveFirst({...opts,gate:g}));
 }
 assert.equal(sql.prepare('SELECT COUNT(*) n FROM raw_payloads').get().n,0);
 }finally{sql.close();}
});
test('reject duplicate ad IDs, nested pointer and oversized batch',async()=>{
 await assert.rejects(()=>prepare([rows[0],rows[0]],archive,now),/ROW_ID/);
 await assert.rejects(()=>prepare([{ad_id:'x',raw:'{"_radar_raw_ref":{}}'}],archive,now),/FRESH_SOURCE_JSON/);
 await assert.rejects(()=>prepare(Array.from({length:201},(_,i)=>({ad_id:String(i),raw:'{}'})),archive,now),/BATCH_LIMIT/);
});
