const FIELDS = [
  "rowid","ad_id","profile_id","observed_at","list_time","price_eur","price_byn",
  "area","rooms","floor","address","title","url","raw_json","first_seen","last_seen","present"
];
const BUCKET_BITS = 10;
const TAG_BYTES = 8;

function hex(bytes) {
  return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
}

function fromHex(value) {
  if (typeof value !== "string" || value.length % 2 || !/^[0-9a-f]*$/i.test(value)) {
    throw new Error("Invalid packed ads hex payload");
  }
  const out = new Uint8Array(value.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = Number.parseInt(value.slice(i*2, i*2+2), 16);
  return out;
}

export async function adFingerprint(adId) {
  const input = new TextEncoder().encode(String(adId));
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", input));
  const bucket = ((digest[0] << 8) | digest[1]) >>> (16 - BUCKET_BITS);
  return {bucket, tagHex: hex(digest.slice(0, TAG_BYTES))};
}

async function decodeBlock(row) {
  const compressed = fromHex(row.payload_hex);
  const stream = new Blob([compressed]).stream().pipeThrough(new DecompressionStream("gzip"));
  const raw = new Uint8Array(await new Response(stream).arrayBuffer());
  const digest = hex(new Uint8Array(await crypto.subtle.digest("SHA-256", raw)));
  if (digest !== String(row.sha256).toLowerCase()) throw new Error("Packed ads block checksum mismatch");
  const values = JSON.parse(new TextDecoder().decode(raw));
  if (!Array.isArray(values) || values.length !== Number(row.row_count)) {
    throw new Error("Packed ads block row count mismatch");
  }
  return values.map(value => {
    if (!Array.isArray(value) || value.length !== FIELDS.length) throw new Error("Packed ads row shape mismatch");
    return Object.fromEntries(FIELDS.map((field, i) => [field, value[i]]));
  });
}

/**
 * Exact lookup in immutable cold blocks. The 64-bit fingerprint only filters
 * candidate blocks; ad_id equality after decompression is authoritative.
 * The table is enabled only after the candidate schema and copy are verified.
 */
export async function lookupPackedAds(db, adIds) {
  const wanted = new Set([...adIds].map(String));
  const byBucket = new Map();
  for (const id of wanted) {
    const fp = await adFingerprint(id);
    const group = byBucket.get(fp.bucket) || new Map();
    group.set(id, fp.tagHex);
    byBucket.set(fp.bucket, group);
  }

  const found = new Map();
  for (const [bucket, ids] of byBucket) {
    const predicates = [...new Set(ids.values())].map(tag => "instr(membership,X'"+tag+"')>0");
    if (!predicates.length) continue;
    const sql = "SELECT block_no,hex(payload) AS payload_hex,sha256,row_count " +
      "FROM kufar_ads_cold_blocks WHERE bucket_id=? AND ("+predicates.join(" OR ")+") ORDER BY block_no";
    const result = await db.prepare(sql).bind(bucket).all();
    for (const block of result.results || []) {
      const rows = await decodeBlock(block);
      for (const row of rows) {
        const id = String(row.ad_id);
        if (!wanted.has(id)) continue;
        if (found.has(id)) throw new Error("Duplicate ad_id across packed archive blocks: "+id);
        row._archived = true;
        found.set(id, row);
      }
    }
  }
  return found;
}

export const packedAdsFields = FIELDS;
