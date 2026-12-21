import test from "node:test";
import assert from "node:assert/strict";
import {
  encodeProfileArchiveIndex,
  encodeProfileArchiveIndexBlocks,
  decodeProfileArchiveIndex,
  loadProfileArchiveIndex,
  updateProfileArchiveIndex,
  saveProfileArchiveIndex
} from "./packed-ads-profile-index.mjs";

test("profile archive index round-trips active and inactive IDs losslessly", async () => {
  const encoded = await encodeProfileArchiveIndex(["100", "200", "300"], ["400", "500"]);
  const decoded = await decodeProfileArchiveIndex({
    payload_hex: encoded.payloadHex,
    sha256: encoded.sha256,
    archived_count: encoded.archivedCount,
    active_count: encoded.activeCount,
    inactive_count: encoded.inactiveCount
  });
  assert.deepEqual([...decoded.activeIds].sort(), ["100", "200", "300"]);
  assert.deepEqual([...decoded.inactiveIds].sort(), ["400", "500"]);
  assert.equal(encoded.archivedCount, 5);
});

test("profile archive index rejects corrupted payload and mismatched counts", async () => {
  const encoded = await encodeProfileArchiveIndex(["1"], ["2"]);
  await assert.rejects(() => decodeProfileArchiveIndex({
    payload_hex: "00" + encoded.payloadHex.slice(2),
    sha256: encoded.sha256,
    archived_count: 2, active_count: 1, inactive_count: 1
  }), /checksum mismatch|gzip|TypeError/i);
  await assert.rejects(() => decodeProfileArchiveIndex({
    payload_hex: encoded.payloadHex,
    sha256: encoded.sha256,
    archived_count: 3, active_count: 1, inactive_count: 2
  }), /count mismatch/);
});

test("profile archive index rejects duplicates and active/inactive overlap", async () => {
  await assert.rejects(() => encodeProfileArchiveIndex(["1", "1"], []), /Duplicate/);
  await assert.rejects(() => encodeProfileArchiveIndex(["1"], ["1"]), /overlap/);
});

test("state transition removes rehydrated ads and confirms disappearance once", async () => {
  let saved;
  const db = { prepare(sql) { return { bind(...args) { return { async all() { return {results:[]}; }, async run() { saved = {sql,args}; return {meta:{changes:1}}; } }; } }; } };
  const state = {activeIds:new Set(["a","b","c"]), inactiveIds:new Set(["d"])};
  const next = await updateProfileArchiveIndex(db,"profile-1",state,{
    remove:["a"], markInactive:["b"], markActive:["d"]
  },"2026-12-21T00:00:00.000Z");
  assert.deepEqual([...next.activeIds].sort(),["c","d"]);
  assert.deepEqual([...next.inactiveIds].sort(),["b"]);
  assert.match(saved.sql,/INSERT INTO kufar_ads_profile_index/);
  assert.match(saved.sql,/X'[0-9a-f]+'/);
  assert.equal(saved.args[0],"profile-1");
});

test("saving the same profile payload uses a deterministic no-op predicate", async () => {
  let saved;
  const db = { prepare(sql) { return { bind(...args) { return { async all() { return {results:[]}; }, async run() { saved = {sql,args}; return {meta:{changes:0}}; } }; } }; } };
  const encoded = await encodeProfileArchiveIndex(["a"],[]);
  await saveProfileArchiveIndex(db,"p",encoded,"2026-12-21T00:00:00.000Z");
  assert.match(saved.sql,/WHERE kufar_ads_profile_index\.sha256<>excluded\.sha256/);
  assert.equal(saved.args[0],"p");
  assert.equal(saved.args[2],encoded.sha256);
});

test("large profile index splits into bounded blocks and preserves all IDs", async () => {
  const active = Array.from({length:9443},(_,i)=>"ad-"+String(i).padStart(6,"0"));
  const blocks = await encodeProfileArchiveIndexBlocks(active,[]);
  assert.ok(blocks.length > 1);
  const restored = [];
  for (const block of blocks) {
    assert.ok(block.payloadHex.length/2 <= 30000);
    const value = await decodeProfileArchiveIndex({
      payload_hex:block.payloadHex,sha256:block.sha256,
      archived_count:block.archivedCount,active_count:block.activeCount,
      inactive_count:block.inactiveCount
    });
    restored.push(...value.activeIds);
  }
  assert.deepEqual(restored.sort(),active.sort());
});

test("loader joins multiple profile index blocks and rejects gaps", async () => {
  const active = Array.from({length:6500},(_,i)=>"active-"+String(i).padStart(5,"0"));
  const inactive = Array.from({length:800},(_,i)=>"inactive-"+String(i).padStart(5,"0"));
  const blocks = await encodeProfileArchiveIndexBlocks(active,inactive);
  const rows = blocks.map((block,block_no)=>({
    profile_id:"profile-x",block_no,payload_hex:block.payloadHex,sha256:block.sha256,
    archived_count:block.archivedCount,active_count:block.activeCount,inactive_count:block.inactiveCount
  }));
  const db = {prepare(sql) { return {bind(...args) { return {async all() {
    return {results:rows.filter(row=>args.includes(row.profile_id))};
  }}; }}; }};
  const loaded = await loadProfileArchiveIndex(db,"profile-x");
  assert.deepEqual([...loaded.activeIds].sort(),active.sort());
  assert.deepEqual([...loaded.inactiveIds].sort(),inactive.sort());
  const brokenRows=rows.map(row=>({...row}));
  if(brokenRows.length>1)brokenRows[1].block_no=9;
  const brokenDb={prepare(sql){return {bind(...args){return {async all(){return {results:brokenRows.filter(row=>args.includes(row.profile_id))};}};}};}};
  if(brokenRows.length>1)await assert.rejects(()=>loadProfileArchiveIndex(brokenDb,"profile-x"),/block sequence gap/);
});

test("profile index block replacement and tail deletion are one atomic D1 batch", async () => {
  const active=Array.from({length:4001},(_,i)=>"atomic-"+i);
  const blocks=await encodeProfileArchiveIndexBlocks(active,[]);
  let batchStatements=[];
  let individualRuns=0;
  const db={
    prepare(sql){return {bind(...args){return {
      async all(){return {results:[{block_no:0},{block_no:1},{block_no:2}]};},
      async run(){individualRuns++;return {meta:{changes:1}};}
    };}};},
    async batch(statements){batchStatements=statements;return statements.map(()=>({meta:{changes:1}}));}
  };
  await saveProfileArchiveIndex(db,"atomic-profile",blocks,"2026-12-21T00:00:00Z");
  assert.equal(batchStatements.length,blocks.length+1);
  assert.equal(individualRuns,0);
});
