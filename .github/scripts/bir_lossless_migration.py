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

class Budget:
    def __init__(self, reads, writes):
        self.read_limit = reads
        self.write_limit = writes
        self.read = self.written = 0
        self.size = None

    def fits(self, reads, writes):
        return self.read + reads <= self.read_limit and self.written + writes <= self.write_limit

    def run(self, sql, params=()):
        result, = query({"sql": sql, "params": list(params)})
        meta = result["meta"]
        self.read += meta["rows_read"]
        self.written += meta["rows_written"]
        self.size = meta["size_after"]
        if not self.fits(0, 0):
            raise RuntimeError(f"D1 budget exceeded: {self.read} reads, {self.written} writes")
        return result


def migrate(limit, budget):
    if not 1 <= limit <= 5000 or not budget.fits(128, 32):
        raise ValueError("Invalid limit or insufficient budget")
    page_sql = ("SELECT ad_id,raw_json FROM kufar_ads_live WHERE ad_id>? "
                "ORDER BY ad_id LIMIT ?")
    plan = budget.run("EXPLAIN QUERY PLAN " + page_sql, ("", 1))["results"]
    if not any("SEARCH" in row["detail"] and "ad_id>?" in row["detail"] for row in plan):
        raise RuntimeError("Indexed ad_id range required")
    if any("TEMP B-TREE" in row["detail"] for row in plan):
        raise RuntimeError("Unbounded sort")
    budget.run("CREATE TABLE IF NOT EXISTS bir_lossless_position "
               "(id INTEGER PRIMARY KEY CHECK(id=1), last_ad_id TEXT NOT NULL)")
    budget.run("INSERT OR IGNORE INTO bir_lossless_position VALUES (1,'')")
    cursor = budget.run("SELECT last_ad_id FROM bir_lossless_position WHERE id=1")["results"][0]["last_ad_id"]
    checked = changed = saved = concurrent = 0
    while changed < limit:
        n = min(25, limit - changed, (budget.read_limit-budget.read-64)//8,
                (budget.write_limit-budget.written-16)//8)
        if n < 1:
            break
        rows = budget.run(page_sql, (cursor, n))["results"]
        if not rows:
            break
        for row in rows:
            original = row["raw_json"]
            if original is None or len(original) <= 1024:
                continue
            value = pack(original)
            if value == original:
                continue
            source = original.encode()
            if unpack_bytes(value) != source:
                raise ValueError("Pre-write verification failed")
            if not budget.fits(64, 16):
                raise RuntimeError("Insufficient verification budget")
            ad_id = row["ad_id"]
            result = budget.run("UPDATE kufar_ads_live SET raw_json=? WHERE ad_id=? AND raw_json=?",
                                (value, ad_id, original))
            count = result["meta"]["changes"]
            if count == 0:
                concurrent += 1
                continue
            if count != 1:
                raise RuntimeError("Unexpected update count")
            current, = budget.run("SELECT raw_json FROM kufar_ads_live WHERE ad_id=?", (ad_id,))["results"]
            if current["raw_json"] != value or unpack_bytes(current["raw_json"]) != source:
                raise ValueError("Readback mismatch")
            changed += 1
            saved += len(source) - len(value.encode())
        last = rows[-1]["ad_id"]
        result = budget.run("UPDATE bir_lossless_position SET last_ad_id=? WHERE id=1 AND last_ad_id=?",
                            (last, cursor))
        if result["meta"]["changes"] != 1:
            raise RuntimeError("Checkpoint changed concurrently")
        cursor = last
        checked += len(rows)
        print(json.dumps(dict(verified=True, examined=checked, compressed=changed, raw_bytes_saved=saved,
                              concurrent_updates=concurrent, cursor=cursor, rows_read=budget.read,
                              rows_written=budget.written, size_after=budget.size)), flush=True)
    return cursor, changed, saved


if __name__ == "__main__":
    migrate(int(os.environ["MIGRATION_LIMIT"]),
            Budget(int(os.environ["READ_BUDGET"]), int(os.environ["WRITE_BUDGET"])))
