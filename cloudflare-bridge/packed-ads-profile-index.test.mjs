import test from "node:test";
import assert from "node:assert/strict";
import {
  encodeProfileArchiveIndex,
  decodeProfileArchiveIndex,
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
  const db = { prepare(sql) { return { bind(...args) { return { async run() { saved = {sql,args}; return {meta:{changes:1}}; } }; } }; } };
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
  const db = { prepare(sql) { return { bind(...args) { return { async run() { saved = {sql,args}; return {meta:{changes:0}}; } }; } }; } };
  const encoded = await encodeProfileArchiveIndex(["a"],[]);
  await saveProfileArchiveIndex(db,"p",encoded,"2026-12-21T00:00:00.000Z");
  assert.match(saved.sql,/WHERE kufar_ads_profile_index\.sha256<>excluded\.sha256/);
  assert.equal(saved.args[0],"p");
  assert.equal(saved.args[1],encoded.sha256);
});
