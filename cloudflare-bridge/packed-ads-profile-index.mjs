const VERSION = 1;
const MAX_IDS_PER_BLOCK = 3000;
const MAX_COMPRESSED_BYTES = 30000;

function hex(bytes) {
  return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
}

function fromHex(value) {
  if (typeof value !== "string" || value.length % 2 || !/^[0-9a-f]*$/i.test(value)) {
    throw new Error("Invalid packed profile index payload");
  }
  const out = new Uint8Array(value.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = Number.parseInt(value.slice(i * 2, i * 2 + 2), 16);
  return out;
}

function normalizeIds(values) {
  if (!Array.isArray(values)) throw new Error("Profile index IDs must be an array");
  const ids = values.map(value => String(value));
  if (ids.some(value => !value || value.length > 128)) throw new Error("Invalid profile index ad_id");
  if (new Set(ids).size !== ids.length) throw new Error("Duplicate ad_id in profile index");
  return ids.sort();
}

async function encodeBlock(active, inactive) {
  const raw = new TextEncoder().encode(JSON.stringify({v: VERSION, active, inactive}));
  const digest = hex(new Uint8Array(await crypto.subtle.digest("SHA-256", raw)));
  const zipped = new Uint8Array(await new Response(
    new Blob([raw]).stream().pipeThrough(new CompressionStream("gzip"))
  ).arrayBuffer());
  if (zipped.length > MAX_COMPRESSED_BYTES) throw new Error("Packed profile index block exceeds safe size");
  return {
    payloadHex: hex(zipped),
    sha256: digest,
    archivedCount: active.length + inactive.length,
    activeCount: active.length,
    inactiveCount: inactive.length
  };
}

export async function encodeProfileArchiveIndex(activeValues, inactiveValues) {
  const active = normalizeIds(activeValues);
  const inactive = normalizeIds(inactiveValues);
  const activeSet = new Set(active);
  if (inactive.some(id => activeSet.has(id))) throw new Error("Profile index active/inactive overlap");
  return encodeBlock(active, inactive);
}

export async function encodeProfileArchiveIndexBlocks(activeValues, inactiveValues) {
  const active = normalizeIds(activeValues);
  const inactive = normalizeIds(inactiveValues);
  const activeSet = new Set(active);
  if (inactive.some(id => activeSet.has(id))) throw new Error("Profile index active/inactive overlap");
  const entries = [
    ...active.map(id => ({active: true, id})),
    ...inactive.map(id => ({active: false, id}))
  ];
  const blocks = [];
  async function appendBounded(part) {
    const a = part.filter(x => x.active).map(x => x.id);
    const i = part.filter(x => !x.active).map(x => x.id);
    try {
      blocks.push(await encodeBlock(a, i));
    } catch (error) {
      if (!String(error?.message || error).includes("exceeds safe size") || part.length < 2) throw error;
      const middle = Math.floor(part.length / 2);
      await appendBounded(part.slice(0, middle));
      await appendBounded(part.slice(middle));
    }
  }
  for (let start = 0; start < entries.length; start += MAX_IDS_PER_BLOCK) {
    await appendBounded(entries.slice(start, start + MAX_IDS_PER_BLOCK));
  }
  return blocks;
}

export async function decodeProfileArchiveIndex(row) {
  const compressed = fromHex(row.payload_hex);
  const stream = new Blob([compressed]).stream().pipeThrough(new DecompressionStream("gzip"));
  const raw = new Uint8Array(await new Response(stream).arrayBuffer());
  const digest = hex(new Uint8Array(await crypto.subtle.digest("SHA-256", raw)));
  if (digest !== String(row.sha256).toLowerCase()) throw new Error("Packed profile index checksum mismatch");
  let value;
  try { value = JSON.parse(new TextDecoder().decode(raw)); }
  catch { throw new Error("Packed profile index JSON is invalid"); }
  if (!value || value.v !== VERSION || !Array.isArray(value.active) || !Array.isArray(value.inactive)) {
    throw new Error("Packed profile index shape mismatch");
  }
  const active = normalizeIds(value.active);
  const inactive = normalizeIds(value.inactive);
  const activeSet = new Set(active);
  if (inactive.some(id => activeSet.has(id))) throw new Error("Profile index active/inactive overlap");
  const archivedCount = active.length + inactive.length;
  if (archivedCount !== Number(row.archived_count) ||
      active.length !== Number(row.active_count) ||
      inactive.length !== Number(row.inactive_count)) {
    throw new Error("Packed profile index count mismatch");
  }
  return {activeIds: new Set(active), inactiveIds: new Set(inactive), sha256: digest};
}

export async function loadProfileArchiveIndexes(db, profileIds) {
  const ids = [...new Set([...profileIds].map(String))];
  const grouped = new Map();
  for (let i = 0; i < ids.length; i += 80) {
    const part = ids.slice(i, i + 80);
    const rows = (await db.prepare(
      "SELECT profile_id,block_no,hex(payload) AS payload_hex,sha256,archived_count,active_count,inactive_count " +
      "FROM kufar_ads_profile_index WHERE profile_id IN (" + part.map(() => "?").join(",") + ") ORDER BY profile_id,block_no"
    ).bind(...part).all()).results || [];
    for (const row of rows) {
      const profile = String(row.profile_id);
      const index = await decodeProfileArchiveIndex(row);
      const state = grouped.get(profile) || {activeIds: new Set(), inactiveIds: new Set(), sha256: null, nextBlock: 0};
      if (Number(row.block_no) !== state.nextBlock++) throw new Error("Packed profile index block sequence gap: "+profile);
      for (const id of index.activeIds) {
        if (state.activeIds.has(id) || state.inactiveIds.has(id)) throw new Error("Duplicate ad_id in profile index blocks: "+id);
        state.activeIds.add(id);
      }
      for (const id of index.inactiveIds) {
        if (state.activeIds.has(id) || state.inactiveIds.has(id)) throw new Error("Duplicate ad_id in profile index blocks: "+id);
        state.inactiveIds.add(id);
      }
      state.sha256 = index.sha256;
      grouped.set(profile, state);
    }
  }
  for (const state of grouped.values()) delete state.nextBlock;
  return grouped;
}

export async function loadProfileArchiveIndex(db, profileId) {
  const found = await loadProfileArchiveIndexes(db, [String(profileId)]);
  return found.get(String(profileId)) || {activeIds: new Set(), inactiveIds: new Set(), sha256: null};
}

/**
 * Store bounded compressed index blocks. BLOBs are emitted as validated hex
 * literals so the adapter also works in the GitHub D1 REST runner.
 */
export async function saveProfileArchiveIndex(db, profileId, encodedBlocks, updatedAt) {
  const blocks = Array.isArray(encodedBlocks) ? encodedBlocks : [encodedBlocks];
  const existing = (await db.prepare(
    "SELECT block_no FROM kufar_ads_profile_index WHERE profile_id=? ORDER BY block_no"
  ).bind(String(profileId)).all()).results || [];
  const statements = [];
  for (let i = 0; i < blocks.length; i++) {
    const block = blocks[i];
    if (!/^[0-9a-f]+$/i.test(block.payloadHex) || block.payloadHex.length % 2) {
      throw new Error("Invalid encoded profile index BLOB");
    }
    const sql = "INSERT INTO kufar_ads_profile_index(profile_id,block_no,payload,sha256,archived_count,active_count,inactive_count,updated_at) " +
      "VALUES(?,?,X'" + block.payloadHex + "',?,?,?,?,?) " +
      "ON CONFLICT(profile_id,block_no) DO UPDATE SET payload=excluded.payload,sha256=excluded.sha256," +
      "archived_count=excluded.archived_count,active_count=excluded.active_count," +
      "inactive_count=excluded.inactive_count,updated_at=excluded.updated_at " +
      "WHERE kufar_ads_profile_index.sha256<>excluded.sha256 OR " +
      "kufar_ads_profile_index.archived_count<>excluded.archived_count";
    statements.push(db.prepare(sql).bind(
      String(profileId), i, block.sha256, block.archivedCount,
      block.activeCount, block.inactiveCount, String(updatedAt)
    ));
  }
  if (existing.some(row => Number(row.block_no) >= blocks.length)) {
    statements.push(db.prepare("DELETE FROM kufar_ads_profile_index WHERE profile_id=? AND block_no>=?")
      .bind(String(profileId), blocks.length));
  }
  if (statements.length) {
    if (typeof db.batch === "function") await db.batch(statements);
    else for (const statement of statements) await statement.run();
  }
}

export async function updateProfileArchiveIndex(db, profileId, state, changes, updatedAt) {
  const active = new Set(state.activeIds);
  const inactive = new Set(state.inactiveIds);
  for (const id of changes.remove || []) { active.delete(String(id)); inactive.delete(String(id)); }
  for (const id of changes.markInactive || []) {
    const key = String(id);
    if (active.delete(key)) inactive.add(key);
  }
  for (const id of changes.markActive || []) {
    const key = String(id);
    if (inactive.delete(key)) active.add(key);
  }
  const encoded = await encodeProfileArchiveIndexBlocks([...active], [...inactive]);
  await saveProfileArchiveIndex(db, profileId, encoded, updatedAt);
  return {activeIds: active, inactiveIds: inactive, sha256: encoded[0]?.sha256 ?? null};
}
