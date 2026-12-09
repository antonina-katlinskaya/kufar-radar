"""Lossless bounded Bir payload migration. No deletes, no age filters, no changes to business columns."""
from __future__ import annotations
import base64, gzip, hashlib, json, os, urllib.request, urllib.error

DB_ID = "d8dd0219-8070-4f48-980d-312eba26209e"
MARKER = '"_radar_raw_v":1'

def pack(raw):
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("Expected listing object")
    if obj.get("_radar_raw_v") == 1 or "_radar_raw_ref" in obj:
        return raw
    source = raw.encode("utf-8")
    compressed = gzip.compress(source, compresslevel=6, mtime=0)
    envelope = {
        "_radar_raw_v": 1,
        "_radar_raw_gzip": base64.b64encode(compressed).decode("ascii"),
        "_radar_raw_sha256": hashlib.sha256(source).hexdigest(),
    }
    if "category" in obj:
        envelope["category"] = obj["category"]
    if "ad_parameters" in obj:
        envelope["ad_parameters"] = [
            x for x in (obj["ad_parameters"] or [])
            if isinstance(x, dict) and x.get("p") in ("category", "year_built")
        ]
    result = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    if len(result.encode("utf-8")) >= len(source):
        return raw
    assert unpack_bytes(result) == source
    return result

def unpack_bytes(value):
    obj = json.loads(value)
    if obj.get("_radar_raw_v") != 1:
        return value.encode("utf-8")
    raw = gzip.decompress(base64.b64decode(obj["_radar_raw_gzip"], validate=True))
    if hashlib.sha256(raw).hexdigest() != obj["_radar_raw_sha256"]:
        raise ValueError("Payload digest mismatch")
    return raw

def query(body):
    url = f'https://api.cloudflare.com/client/v4/accounts/{os.environ["CF_ACCOUNT_ID"]}/d1/database/{DB_ID}/query'
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode(), headers={
        "Authorization": "Bearer " + os.environ["CF_D1_API_TOKEN"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            result = json.load(r)
    except urllib.error.HTTPError as e:
        # Never echo listing data, request parameters or secrets.
        raise RuntimeError(f"D1 HTTP {e.code}") from None
    if not result.get("success") or any(not x.get("success") for x in result.get("result", [])):
        raise RuntimeError("D1 rejected statement")
    return result["result"]

def select(sql, params=()):
    return query({"sql": sql, "params": list(params)})[0]["results"]

def migrate(limit):
    assert 1 <= limit <= 2000
    before = select("SELECT COUNT(*) AS n FROM kufar_ads_live")[0]["n"]
    checked = changed = saved = concurrent = skipped = 0
    cursor = ""
    meta_size = None
    while checked < limit:
        candidates = select(
            "SELECT ad_id,raw_json,observed_at FROM kufar_ads_live "
            "WHERE ad_id>? AND length(raw_json)>1024 AND instr(raw_json,?)=0 "
            "ORDER BY ad_id LIMIT ?", [cursor, MARKER, min(50, limit-checked)])
        if not candidates:
            break
        cursor = candidates[-1]["ad_id"]
        checked += len(candidates)
        prepared = []
        for r in candidates:
            value = pack(r["raw_json"])
            if value == r["raw_json"]:
                skipped += 1
                continue
            assert unpack_bytes(value) == r["raw_json"].encode("utf-8")
            prepared.append((r, value))
        for start in range(0, len(prepared), 10):
            batch = prepared[start:start+10]
            statements = [
                {"sql": "UPDATE kufar_ads_live SET raw_json=? WHERE ad_id=? AND raw_json=?",
                 "params": [v, r["ad_id"], r["raw_json"]]}
                for r, v in batch
            ]
            response = query({"batch": statements})
            assert len(response) == len(batch)
            updated = {}
            for (r, v), res in zip(batch, response):
                m = res.get("meta") or {}
                n = m.get("changes")
                assert n in (0, 1)
                if n == 1:
                    updated[r["ad_id"]] = (r, v)
                    changed += 1
                    saved += len(r["raw_json"].encode()) - len(v.encode())
                    meta_size = m.get("size_after", meta_size)
                else:
                    concurrent += 1
            if updated:
                ids = list(updated)
                current = select(
                    "SELECT ad_id,raw_json,observed_at FROM kufar_ads_live WHERE ad_id IN (" +
                    ",".join("?" for _ in ids) + ")", ids)
                assert len(current) == len(ids), "An updated record is missing"
                for r in current:
                    old, expected = updated[r["ad_id"]]
                    if r["raw_json"] == expected:
                        assert unpack_bytes(r["raw_json"]) == old["raw_json"].encode()
                    else:
                        # A normal collector may update a card after our compare-and-swap.
                        # Preserve that newer value; verify its envelope if compressed.
                        if r["observed_at"] == old["observed_at"]:
                            raise RuntimeError("Unexpected payload change during readback")
                        unpack_bytes(r["raw_json"])
                        concurrent += 1
    after = select("SELECT COUNT(*) AS n FROM kufar_ads_live")[0]["n"]
    assert after >= before, "Record count decreased"
    print(json.dumps({"verified": True, "before_rows": before, "after_rows": after,
        "examined": checked, "compressed": changed, "skipped_small_saving": skipped,
        "concurrent_updates": concurrent, "raw_bytes_saved": saved,
        "reported_database_bytes": meta_size, "deleted_rows": 0}))

if __name__ == "__main__":
    migrate(int(os.environ.get("MIGRATION_LIMIT", "250")))
