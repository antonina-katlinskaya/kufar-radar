"""One-time bounded D1 import experiment; only the named new scratch database.
Never touches existing databases. No actual listings or private data.
"""
import os,json,hashlib,time,urllib.request,urllib.error
from urllib.parse import urlparse
ACCOUNT=os.environ["CF_ACCOUNT_ID"]
TOKEN=os.environ["CF_D1_API_TOKEN"]
ID="01b1b46e-818e-446d-89c1-c74764bfd821"
NAME="bir-stage28-canary-20261212"
BASE=f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/d1/database/{ID}"
HEAD={"Authorization":"Bearer "+TOKEN,"Content-Type":"application/json"}
def req(url,body=None):
    data=None if body is None else json.dumps(body).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url,data=data,headers=HEAD),timeout=60) as f:r=json.load(f)
    except urllib.error.HTTPError as e:raise RuntimeError("D1 HTTP "+str(e.code)) from None
    if not r.get("success"):raise RuntimeError("D1 returned failure")
    return r["result"]
def query(sql,params=None):
    return req(BASE+"/query",{"sql":sql,"params":params or []})[0]
def imports(sql):
    blob=sql.encode("utf-8");assert len(blob)<100000
    etag=hashlib.md5(blob).hexdigest()
    a=req(BASE+"/import",{"action":"init","etag":etag})
    u=a["upload_url"]
    assert urlparse(u).scheme=="https"
    with urllib.request.urlopen(urllib.request.Request(u,data=blob,method="PUT"),timeout=90) as f:
        assert f.headers["ETag"].strip('"')==etag
    r=req(BASE+"/import",{"action":"ingest","etag":etag,"filename":a["filename"]})
    for _ in range(90):
        if r["status"]=="complete":return r
        if r["status"]!="active":raise RuntimeError("Unexpected import status")
        time.sleep(2);r=req(BASE+"/import",{"action":"poll","current_bookmark":r["at_bookmark"]})
    raise RuntimeError("Import timeout")
def usage(r):
    m=r.get("meta") or r.get("result",{}).get("meta") or {}
    return {k:m.get(k) for k in ("rows_read","rows_written","size_after")}
def main():
    db=req(BASE);assert db["uuid"]==ID and db["name"]==NAME and db["file_size"]<100000
    assert not query("SELECT name FROM sqlite_schema WHERE name='canary'")["results"],"Canary already populated; do not retry writes"
    # Synthetic data, exactly 128 rows, 2 explicit indexes, one autoincrement sequence.
    sql="CREATE TABLE canary(id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, observed TEXT NOT NULL, payload TEXT NOT NULL);\n"
    sql+="CREATE UNIQUE INDEX canary_code ON canary(code);\nCREATE INDEX canary_observed ON canary(observed);\n"
    for i in range(1,129):
        sql+=f"INSERT INTO canary(id,code,observed,payload) VALUES({i},'test-{i:04d}','2026-12-12T00:00:00Z','{{\"value\":{i}}}');\n"
    first=imports(sql)
    verify=query("SELECT COUNT(*) AS n, SUM(id) AS total FROM canary")
    assert verify["results"]==[{"n":128,"total":8256}]
    plan=query("EXPLAIN QUERY PLAN SELECT id FROM canary WHERE code=?",["test-0064"])
    assert any("canary_code" in r["detail"] for r in plan["results"])
    # Actual D1 batch transaction: first valid statement must roll back on
    # unique violation in the second, just as a migration chunk would.
    before=query("SELECT COUNT(*) AS n FROM canary")["results"][0]["n"]
    failed=False
    try:
        b=req(BASE+"/query",{"batch":[{"sql":"INSERT INTO canary(code,observed,payload) VALUES(?,?,?)","params":["rolled-back","2026-12-12","{}"]},{"sql":"INSERT INTO canary(code,observed,payload) VALUES(?,?,?)","params":["test-0001","2026-12-12","{}"]}]})
        failed=any(not x.get("success",False) for x in b)
    except RuntimeError:failed=True
    assert failed and query("SELECT COUNT(*) AS n FROM canary")["results"][0]["n"]==before
    assert not query("SELECT id FROM canary WHERE code=?",["rolled-back"])["results"]
    # Repeated idempotent transfer of a bounded delta and exact reversion.
    add=query("INSERT INTO canary(code,observed,payload) VALUES(?,?,?) ON CONFLICT(code) DO NOTHING",["delta","2026-12-12","{}"])
    again=query("INSERT INTO canary(code,observed,payload) VALUES(?,?,?) ON CONFLICT(code) DO NOTHING",["delta","2026-12-12","{}"])
    assert query("SELECT COUNT(*) AS n FROM canary")["results"][0]["n"]==129
    remove=query("DELETE FROM canary WHERE code=?",["delta"])
    assert query("SELECT COUNT(*) AS n, SUM(id) AS total FROM canary")["results"]==verify["results"]
    print("STAGE28_D1_CANARY "+json.dumps({"db_id":ID,"synthetic_rows":128,"import_usage":usage(first),"import_status":first["status"],"query_usage":usage(verify),"insert_usage":usage(add),"repeat_usage":usage(again),"delete_usage":usage(remove),"atomic_failed_batch_rolled_back":True,"idempotent_delta":True,"rollback_original_rows":True,"production_writes":0},sort_keys=True),flush=True)
if __name__=="__main__":main()
