const VERSION = 1;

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

export async function encodeProfileArchiveIndex(activeValues, inactiveValues) {
  const active = normalizeIds(activeValues);
  const inactive = normalizeIds(inactiveValues);
  const activeSet = new Set(active);
  if (inactive.some(id => activeSet.has(id))) throw new Error("Profile index active/inactive overlap");
  const raw = new TextEncoder().encode(JSON.stringify({v: VERSION, active, inactive}));
  const digest = hex(new Uint8Array(await crypto.subtle.digest("SHA-256", raw)));
  const zipped = new Uint8Array(await new Response(
    new Blob([raw]).stream().pipeThrough(new CompressionStream("gzip"))
  ).arrayBuffer());
  return {
    payloadHex: hex(zipped),
    sha256: digest,
    archivedCount: active.length + inactive.length,
    activeCount: active.length,
    inactiveCount: inactive.length
  };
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
  const found = new Map();
  for (let i = 0; i < ids.length; i += 80) {
    const part = ids.slice(i, i + 80);
    const rows = (await db.prepare(
      "SELECT profile_id,hex(payload) AS payload_hex,sha256,archived_count,active_count,inactive_count " +
      "FROM kufar_ads_profile_index WHERE profile_id IN (" + part.map(() => "?").join(",") + ")"
    ).bind(...part).all()).results || [];
    for (const row of rows) found.set(String(row.profile_id), await decodeProfileArchiveIndex(row));
  }
  return found;
}

export async function loadProfileArchiveIndex(db, profileId) {
  const row = await db.prepare(
    "SELECT hex(payload) AS payload_hex,sha256,archived_count,active_count,inactive_count " +
    "FROM kufar_ads_profile_index WHERE profile_id=?"
  ).bind(String(profileId)).first();
  if (!row) return {activeIds: new Set(), inactiveIds: new Set(), sha256: null};
  return decodeProfileArchiveIndex(row);
}

/**
 * Upsert a single compressed profile index row. The BLOB is emitted as a
 * validated hex literal, so the adapter also works in the GitHub D1 REST runner.
 * Identical indexes are no-ops and do not consume D1 write quota.
 */
export async function saveProfileArchiveIndex(db, profileId, encoded, updatedAt) {
  if (!/^[0-9a-f]+$/i.test(encoded.payloadHex) || encoded.payloadHex.length % 2) {
    throw new Error("Invalid encoded profile index BLOB");
  }
  const sql = "INSERT INTO kufar_ads_profile_index(profile_id,payload,sha256,archived_count,active_count,inactive_count,updated_at) " +
    "VALUES(?,X'" + encoded.payloadHex + "',?,?,?,?,?) " +
    "ON CONFLICT(profile_id) DO UPDATE SET payload=excluded.payload,sha256=excluded.sha256," +
    "archived_count=excluded.archived_count,active_count=excluded.active_count," +
    "inactive_count=excluded.inactive_count,updated_at=excluded.updated_at " +
    "WHERE kufar_ads_profile_index.sha256<>excluded.sha256 OR " +
    "kufar_ads_profile_index.archived_count<>excluded.archived_count";
  return db.prepare(sql).bind(
    String(profileId), encoded.sha256, encoded.archivedCount,
    encoded.activeCount, encoded.inactiveCount, String(updatedAt)
  ).run();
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
  const encoded = await encodeProfileArchiveIndex([...active], [...inactive]);
  await saveProfileArchiveIndex(db, profileId, encoded, updatedAt);
  return {activeIds: active, inactiveIds: inactive, sha256: encoded.sha256};
}
