import {DatabaseSync} from 'node:sqlite';
import {gzipSync} from 'node:zlib';
import {createHash} from 'node:crypto';
import assert from 'node:assert/strict';
import {archivedProfiles,linkedArchivedProfile} from './profile-archive.mjs';
import {marketAccounts,marketAccountPlan,linkedMarketProfile,marketBatches} from './worker-shadow.mjs';
function dbAdapter(){
 const raw=new DatabaseSync(':memory:');
 raw.exec(`CREATE TABLE kufar_profiles(profile_id TEXT PRIMARY KEY,account_id TEXT UNIQUE,company TEXT,contact_names TEXT,profile_url TEXT,source TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,first_seen TEXT NOT NULL,last_seen TEXT);
 CREATE TABLE kufar_ads_live(ad_id TEXT PRIMARY KEY,profile_id TEXT);
 CREATE TABLE compact_profile_blocks(block_id INTEGER PRIMARY KEY,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL);
 CREATE TABLE compact_profile_lookup(account_id TEXT PRIMARY KEY NOT NULL,block_id INTEGER NOT NULL,slot INTEGER NOT NULL) WITHOUT ROWID;`);
 let reads=0,writes=0;
 function prepare(sql){return {bind(...args){return {async all(){reads++;return {results:raw.prepare(sql).all(...args)}},async first(){reads++;return raw.prepare(sql).get(...args)??null},async run(){const r=raw.prepare(sql).run(...args);writes+=r.changes;return {meta:{changes:r.changes}}}}}}}
 return {raw,prepare,async batch(statements){raw.exec('BEGIN');try{const result=[];for(const s of statements)result.push(await s.run());raw.exec('COMMIT');return result}catch(e){raw.exec('ROLLBACK');throw e}},meter:()=>({reads,writes})};
}
const makeRow=(n,id)=>[n,'account:'+id,id,'Company '+id,'Contact',null,'market_discovery',1,'2026-01-01',null];
const put=(db,id,rows,bad=false)=>{
 const payload=Buffer.from(JSON.stringify(rows));const sha=createHash('sha256').update(payload).digest('hex');
 db.raw.prepare('INSERT INTO compact_profile_blocks VALUES(?,?,?,?)').run(id,gzipSync(payload),bad?'0'.repeat(64):sha,rows.length);
 for(const [slot,r] of rows.entries())db.raw.prepare('INSERT INTO compact_profile_lookup VALUES(?,?,?)').run(r[2],id,slot);
};
const hot=(db,id,account=id)=>db.raw.prepare("INSERT INTO kufar_profiles(profile_id,account_id,source,first_seen) VALUES(?,?,'market_discovery','2026-02-01')").run('account:'+id,account);
const ad=(db,id,profile)=>db.prepare('INSERT INTO kufar_ads_live VALUES(?,?)').bind(id,profile);
const count=(db,t)=>db.raw.prepare('SELECT COUNT(*) n FROM '+t).get().n;
const db=dbAdapter();const rows=[makeRow(1,'arch-a'),makeRow(2,'arch-b')];put(db,1,rows);hot(db,'hot-a');
const ads=new Map([['ad1',{account_id:'arch-a'}],['ad2',{account_id:'arch-b'}],['ad3',{account_id:'hot-a'}],['ad4',{account_id:'fresh'}]]);
const {known,archive}=await marketAccounts(db,ads);
assert.deepEqual([...known],['account:hot-a']);assert.equal(archive.size,2);
assert.deepEqual(archive.get('account:arch-a').row,rows[0]);
assert.equal(db.meter().writes,0);
assert.equal(marketAccountPlan('arch-a',{profile_id:'other'},known).register,false);
assert.equal(marketAccountPlan('arch-a',null,known).register,true);
assert.equal(await marketBatches(db,[{writes:[ad(db,'ad1','account:arch-a'),...linkedArchivedProfile(db,archive.get('account:arch-a'),'ad1','account:arch-a')],profileStatement:false}]),0);
assert.deepEqual(Object.values(db.raw.prepare('SELECT profile_id,account_id,company,contact_names,profile_url,source,enabled,first_seen,last_seen FROM kufar_profiles WHERE profile_id=?').get('account:arch-a')),rows[0].slice(1));
assert.equal(count(db,'compact_profile_lookup'),1);assert.equal(count(db,'compact_profile_blocks'),1);
// Repeated archived statement after lookup retirement is harmless; no duplicate.
await db.batch(linkedArchivedProfile(db,archive.get('account:arch-a'),'ad1','account:arch-a'));
assert.equal(count(db,'kufar_profiles'),2);
// No linked ad => no profile, no retirement.
await db.batch(linkedArchivedProfile(db,archive.get('account:arch-b'),'absent','account:arch-b'));assert.equal(count(db,'compact_profile_lookup'),1);
// Ordinary registration may not overwrite a still archived logical account.
await db.batch([ad(db,'ad2','account:arch-b'),linkedMarketProfile(db,marketAccountPlan('arch-b',null,known),'ad2','bad','bad','2026-12-19')]);assert.equal(count(db,'kufar_profiles'),2);
// Ordinary fresh ad still registers; hot account already known is unchanged.
assert.equal(await marketBatches(db,[{writes:[ad(db,'ad4','account:fresh'),linkedMarketProfile(db,marketAccountPlan('fresh',null,known),'ad4','New','C','2026-12-19')],profileStatement:true}]),1);
// Conflicting owner rolls back the whole group, including the new ad.
hot(db,'different','arch-b');
await assert.rejects(db.batch([ad(db,'conflict','account:arch-b'),...linkedArchivedProfile(db,archive.get('account:arch-b'),'conflict','account:arch-b')]));
assert.equal(db.raw.prepare("SELECT COUNT(*) n FROM kufar_ads_live WHERE ad_id='conflict'").get().n,0);assert.equal(count(db,'compact_profile_lookup'),1);
// Corruption and wrong lookup fail closed, never silently treat as unfound.
put(db,2,[makeRow(3,'broken')],true);await assert.rejects(archivedProfiles(db,['account:broken']),/checksum/);
db.raw.prepare('INSERT INTO compact_profile_lookup VALUES(?,?,?)').run('wrong',1,1);await assert.rejects(archivedProfiles(db,['account:wrong']),/identity/);
// A stale lookup removed before the batch without materializing the profile must abort.
const stale=dbAdapter();put(stale,1,[makeRow(5,'stale')]);
const staleEntry=(await archivedProfiles(stale,['account:stale'])).get('account:stale');
stale.raw.exec("DELETE FROM compact_profile_lookup");
await assert.rejects(stale.batch([ad(stale,'stale-ad','account:stale'),...linkedArchivedProfile(stale,staleEntry,'stale-ad','account:stale')]));
assert.equal(count(stale,'kufar_ads_live'),0);
// A concurrent hot profile with mismatched account is also rejected.
const wrongOwner=dbAdapter();put(wrongOwner,1,[makeRow(5,'owner')]);
const ownerEntry=(await archivedProfiles(wrongOwner,['account:owner'])).get('account:owner');
hot(wrongOwner,'owner','different-owner');
await assert.rejects(wrongOwner.batch([ad(wrongOwner,'owner-ad','account:owner'),...linkedArchivedProfile(wrongOwner,ownerEntry,'owner-ad','account:owner')]));
assert.equal(count(wrongOwner,'kufar_ads_live'),0);
console.log('SHADOW_TEST_OK: hot, cold, fresh, old-owner, idempotence, missing ad, atomic rollback, checksum, lookup validation');
if(process.env.PROFILE_FIXTURE){
 const {readFileSync}=await import('node:fs');const f=JSON.parse(readFileSync(process.env.PROFILE_FIXTURE,'utf8'));
 const d=dbAdapter();
 d.raw.prepare('INSERT INTO compact_profile_blocks VALUES(?,?,?,?)').run(1,Buffer.from(f.payload,'base64'),f.sha256,f.rows.length);
 for(const [slot,r] of f.rows.entries())d.raw.prepare('INSERT INTO compact_profile_lookup VALUES(?,?,?)').run(r[2],1,slot);
 const result=await archivedProfiles(d,f.rows.map(r=>r[1]));
 if(result.size!==128||!f.rows.every(r=>JSON.stringify(result.get(r[1])?.row)===JSON.stringify(r)))throw Error('Real snapshot lookup mismatch');
 for(const [i,r] of f.rows.slice(0,10).entries()){
   const id='synthetic-ad-'+i;
   await d.batch([ad(d,id,r[1]),...linkedArchivedProfile(d,result.get(r[1]),id,r[1])]);
   const actual=d.raw.prepare('SELECT profile_id,account_id,company,contact_names,profile_url,source,enabled,first_seen,last_seen FROM kufar_profiles WHERE profile_id=?').get(r[1]);
   if(JSON.stringify(Object.values(actual))!==JSON.stringify(r.slice(1)))throw Error('Real snapshot restored value mismatch');
 }
 if(count(d,'compact_profile_lookup')!==118||count(d,'compact_profile_blocks')!==1||count(d,'kufar_profiles')!==10)throw Error('Actual sample cardinality mismatch');
 console.log('ACTUAL_SNAPSHOT_SHADOW_OK: 128 exact lookups, 10 transactional restores, 118 retained lookups; no D1 requests');
}
// Grouped lookup coexists with previously imported direct archive blocks.
function createBuckets(db){
 db.raw.exec("CREATE TABLE compact_profile_buckets(bucket_id INTEGER NOT NULL,block_number INTEGER NOT NULL,membership BLOB NOT NULL,membership_sha256 TEXT NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,PRIMARY KEY(bucket_id,block_number)) WITHOUT ROWID");
}
const sha=x=>createHash('sha256').update(x).digest('hex');
function tag(account){const h=createHash('sha256').update(account).digest();return {bucket:(h[0]<<4)|(h[1]>>4),bytes:h.subarray(0,8)}}
function putBuckets(db,rows){
 const groups=new Map();
 for(const r of rows){const {bucket}=tag(r[2]);if(!groups.has(bucket))groups.set(bucket,[]);groups.get(bucket).push(r);}
 for(const [bucket,group] of groups){
   for(let i=0;i<group.length;i+=128){
     const part=group.slice(i,i+128),raw=Buffer.from(JSON.stringify(part));
     const membership=Buffer.concat(part.map(r=>tag(r[2]).bytes).sort(Buffer.compare));
     db.raw.prepare("INSERT INTO compact_profile_buckets VALUES(?,?,?,?,?,?,?)").run(bucket,i/128,membership,sha(membership),gzipSync(raw),sha(raw),part.length);
   }
 }
}
const mixed=dbAdapter();createBuckets(mixed);put(mixed,1,[makeRow(11,'direct')]);putBuckets(mixed,[makeRow(12,'grouped'),makeRow(13,'grouped2')]);hot(mixed,'hot-mixed');
const mixedAccounts=await marketAccounts(mixed,new Map([['1',{account_id:'direct'}],['2',{account_id:'grouped'}],['3',{account_id:'hot-mixed'}],['4',{account_id:'no-such'}]]));
assert.deepEqual([...mixedAccounts.known],['account:hot-mixed']);assert.equal(mixedAccounts.archive.size,2);
assert.equal(mixedAccounts.archive.get('account:grouped').kind,'bucket');
await mixed.batch([ad(mixed,'g-ad','account:grouped'),...linkedArchivedProfile(mixed,mixedAccounts.archive.get('account:grouped'),'g-ad','account:grouped')]);
assert.equal(count(mixed,'compact_profile_buckets'),2);assert.equal(count(mixed,'kufar_profiles'),2);
const afterMixed=await marketAccounts(mixed,new Map([['1',{account_id:'grouped'}]]));assert.equal(afterMixed.archive.size,0);assert.equal(afterMixed.known.size,1);
const groupedStale=await archivedProfiles(mixed,['account:grouped2']);mixed.raw.prepare('DELETE FROM compact_profile_buckets WHERE bucket_id=?').run(tag('grouped2').bucket);
await assert.rejects(mixed.batch([ad(mixed,'g-stale','account:grouped2'),...linkedArchivedProfile(mixed,groupedStale.get('account:grouped2'),'g-stale','account:grouped2')]));
assert.equal(mixed.raw.prepare("SELECT COUNT(*) n FROM kufar_ads_live WHERE ad_id='g-stale'").get().n,0);
const corrupt=dbAdapter();createBuckets(corrupt);putBuckets(corrupt,[makeRow(14,'broken-member')]);corrupt.raw.exec("UPDATE compact_profile_buckets SET membership_sha256='broken'");
await assert.rejects(archivedProfiles(corrupt,['account:broken-member']),/membership checksum/);
console.log('BUCKET_SHADOW_OK: mixed direct/grouped archive, exact lookup, hot precedence, stale rollback, corrupted membership rejected');
if(process.env.PROFILE_FIXTURE){
 const {readFileSync}=await import('node:fs');const f=JSON.parse(readFileSync(process.env.PROFILE_FIXTURE,'utf8'));
 const d=dbAdapter();createBuckets(d);put(d,1,f.rows.slice(0,32));putBuckets(d,f.rows.slice(32));
 const all=await archivedProfiles(d,f.rows.map(r=>r[1]));
 if(all.size!==128||!f.rows.every(r=>JSON.stringify(all.get(r[1])?.row)===JSON.stringify(r)))throw Error('Real mixed archive exact lookup mismatch');
 for(const [i,r] of f.rows.slice(32,42).entries()){
   const id='g-real-'+i;await d.batch([ad(d,id,r[1]),...linkedArchivedProfile(d,all.get(r[1]),id,r[1])]);
   const actual=d.raw.prepare('SELECT profile_id,account_id,company,contact_names,profile_url,source,enabled,first_seen,last_seen FROM kufar_profiles WHERE profile_id=?').get(r[1]);
   if(JSON.stringify(Object.values(actual))!==JSON.stringify(r.slice(1)))throw Error('Real grouped profile restored value mismatch');
 }
 console.log('ACTUAL_MIXED_ARCHIVE_OK: 32 direct plus 96 grouped exact lookups; 10 grouped transactional restores');
}
