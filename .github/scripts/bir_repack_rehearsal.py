"""Rehearsal only. Production database IDs are deliberately rejected."""
import argparse
import json
import os
import urllib.request

TEST_ID = "78808ef4-bf16-463a-8375-bd89a27ade4d"
COLS = "ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present"
SOURCE = "repack_v2_source"
TARGET = "repack_v2_target"
STATE = "repack_v2_state"
BATCH = 200

class D1:
    def __init__(self):
        self.reads = self.writes = 0
        self.url = "https://api.cloudflare.com/client/v4/accounts/" + os.environ["CLOUDFLARE_ACCOUNT_ID"] + "/d1/database/" + TEST_ID + "/query"
        self.token = os.environ["CLOUDFLARE_API_TOKEN"]

    def query(self, sql, params=()):
        # Conservative reservation for bounded 400-row rehearsal only.
        # Not a guarantee for arbitrary SQL or concurrent external writers.
        read_reserve, write_reserve = (10, 10) if sql.startswith(f"UPDATE {STATE} SET cursor=") else (4000, 900)
        if sql.startswith("SELECT name FROM sqlite_schema WHERE type='table' AND name IN"):
            read_reserve, write_reserve = 200, 0
        if self.reads + read_reserve > 12000 or self.writes + write_reserve > 1200:
            raise RuntimeError("Insufficient rehearsal quota reserve")
        req = urllib.request.Request(self.url, data=json.dumps({"sql":sql,"params":list(params)}).encode(), headers={"Authorization":"Bearer "+self.token,"Content-Type":"application/json"})
        with urllib.request.urlopen(req, timeout=60) as response:
            data = json.load(response)
        if not data["success"] or not all(r["success"] for r in data["result"]):
            raise RuntimeError("D1 query failed")
        for r in data["result"]:
            self.reads += r["meta"]["rows_read"]
            self.writes += r["meta"]["rows_written"]
        print(json.dumps({"operation":sql.split()[0],"reads":self.reads,"writes":self.writes}), flush=True)
        if self.reads > 12000 or self.writes > 1200:
            raise RuntimeError("Unexpected usage; stop and inspect committed state")
        return data["result"][-1]["results"]

def copy_batch(db):
    cursor = db.query(f"SELECT cursor FROM {STATE} WHERE id=1")[0]["cursor"]
    rows = db.query(f"SELECT ad_id FROM {SOURCE} WHERE ad_id>? ORDER BY ad_id LIMIT {BATCH}", (cursor,))
    if not rows:
        return False
    end = rows[-1]["ad_id"]
    db.query(f"INSERT OR IGNORE INTO {TARGET} ({COLS}) SELECT {COLS} FROM {SOURCE} WHERE ad_id>? AND ad_id<=?", (cursor,end))
    # A crash before this checkpoint is safe: replay uses INSERT OR IGNORE.
    db.query(f"UPDATE {STATE} SET cursor=? WHERE id=1 AND cursor=?", (end,cursor))
    return True

def compare(db):
    # Small rehearsal only; production needs bounded key-range verification.
    result = db.query(f"SELECT (SELECT count(*) FROM {SOURCE}) source_count,(SELECT count(*) FROM {TARGET}) target_count,(SELECT count(*) FROM (SELECT {COLS} FROM {SOURCE} EXCEPT SELECT {COLS} FROM {TARGET})) missing,(SELECT count(*) FROM (SELECT {COLS} FROM {TARGET} EXCEPT SELECT {COLS} FROM {SOURCE})) extra")[0]
    if result["missing"] or result["extra"] or result["source_count"] != result["target_count"]:
        raise RuntimeError("Mismatch: "+json.dumps(result))
    return result

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["copy","verify"])
    args = parser.parse_args()
    db = D1()
    result = {"more":copy_batch(db)} if args.action == "copy" else compare(db)
    print(json.dumps({"result":result,"reads":db.reads,"writes":db.writes}))

if __name__ == "__main__":
    main()
