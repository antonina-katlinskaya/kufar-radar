import test from "node:test";
import assert from "node:assert/strict";
import {gzipSync} from "node:zlib";
import {createHash} from "node:crypto";
import {adFingerprint,lookupPackedAds,packedAdsFields} from "./packed-ads-archive.mjs";
import {restorePackedAd} from "./worker.mjs";

const row=(id,profile="11093294")=>[
  Number(id),String(id),profile,"2026-12-18T00:00:00Z",null,100000,350000,48.6,1,5,
  "Минск","Тест","https://example.invalid/"+id,"{}", "2026-01-01T00:00:00Z",
  "2026-12-18T00:00:00Z",0
];

function mockDb(rows) {
  const grouped=new Map();
  for(const value of rows) {
    const id=String(value[1]),fp=awaitableFingerprint(id);
    const list=grouped.get(fp.bucket)||[];
    list.push({value,tag:Buffer.from(fp.tagHex,"hex")});
    grouped.set(fp.bucket,list);
  }
  const blocks=[];
  for(const [bucket,items] of grouped) {
    const values=items.map(x=>x.value);
    const raw=Buffer.from(JSON.stringify(values));
    const payload=gzipSync(raw,{level:9,mtime:0});
    const membership=Buffer.concat(items.map(x=>x.tag).sort(Buffer.compare));
    blocks.push({bucket_id:bucket,membership,payload_hex:payload.toString("hex"),
      sha256:createHash("sha256").update(raw).digest("hex"),row_count:values.length});
  }
  return {
    prepare(sql) {
      return {bind(bucket) {return {async all() {
        const tags=[...sql.matchAll(/X'([0-9a-f]+)'/gi)].map(x=>Buffer.from(x[1],"hex"));
        const results=blocks.filter(block=>block.bucket_id===bucket &&
          tags.some(tag=>block.membership.indexOf(tag)>=0));
        return {results};
      }}}};
    }
  };
}

function awaitableFingerprint(id) {
  const digest=createHash("sha256").update(String(id)).digest();
  return {bucket:digest.readUInt16BE(0) >>> 6,tagHex:digest.subarray(0,8).toString("hex")};
}

test("fingerprint matches the shared SHA-256 bucket contract",async()=>{
  const actual=await adFingerprint("123456");
  assert.deepEqual(actual,awaitableFingerprint("123456"));
});

test("lookup returns exact archived ads and ignores absent IDs",async()=>{
  const source=[row("123456"),row("234567"),row("345678")];
  const found=await lookupPackedAds(mockDb(source),["123456","345678","not-present"]);
  assert.deepEqual([...found.keys()].sort(),["123456","345678"]);
  assert.equal(found.get("123456")._archived,true);
  assert.equal(found.get("123456").profile_id,"11093294");
  assert.equal(found.get("345678").present,0);
  assert.equal(packedAdsFields.length,17);
});

test("checksum corruption fails closed",async()=>{
  const db=mockDb([row("123456")]);
  const broken={
    prepare(sql) {
      const original=db.prepare(sql);
      return {bind(bucket) {const q=original.bind(bucket);return {async all(){
        const result=await q.all();
        if(result.results.length)result.results[0].sha256="0".repeat(64);
        return result;
      }}}};
    }
  };
  await assert.rejects(()=>lookupPackedAds(broken,["123456"]),/checksum mismatch/);
});

test("rehydration allocates a new rowid instead of colliding with newer hot rows",()=>{
  const old=Object.fromEntries(packedAdsFields.map((k,i)=>[k,row("123456")[i]]));
  const db={prepare(sql){assert.ok(!sql.includes("(rowid,"));return {bind(...params){assert.equal(params.length,16);assert.equal(params[0],old.ad_id);assert.equal(params.at(-3),old.first_seen);assert.equal(params.at(-1),1);return params;}};}};
  restorePackedAd(db,old,{present:1});
});
