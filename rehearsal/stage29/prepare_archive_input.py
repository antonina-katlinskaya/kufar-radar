"""Recover pinned historical packets and verify exact archive metadata.
This preparation step is intentionally separate from offline checkpoint tests.
Only one existing archive is consulted, read-only, with a fixed 5,000-row cap.
"""
import json,os,sys,gzip
from pathlib import Path
import pysqlite3 as sqlite
from rehearsal.stage27.envelope import legacy_decrypt,sha,canonical
from rehearsal.stage27.verify import verify_packets
from rehearsal.stage28.d1_overlay_transport import D1Rest
def main():
    source,out=map(Path,sys.argv[1:3])
    token=os.environ.pop("CF_D1_API_TOKEN");account=os.environ.pop("CF_ACCOUNT_ID")
    inv=json.loads(Path("rehearsal/stage27/legacy_inventory.json").read_text())
    packets=[]
    for item in inv:
        if item["tag"]!="bir-payload-2026-12":continue
        raw=(source/item["name"]).read_bytes()
        assert len(raw)==item["bytes"] and sha(raw)==item["sha256"]
        kind,payload=legacy_decrypt(raw,token);assert kind=="payload-packet"
        packets.append(({"kind":kind,"legacy_tag":item["tag"],"legacy_name":item["name"],"legacy_sha256":item["sha256"],"format":"json-gzip"},payload))
    _,by_hash,report=verify_packets(packets)
    assert len(packets)==18 and report["unique_payloads"]==3500
    i="fdb1168b-6b59-4c78-8986-8b1b68c36929"
    db=D1Rest(account,token,i,readonly=True,expected_name="bir-raw-history-01",allowed_ids={i})
    rows=[];cursor=""
    for _ in range(60):
        part=db.query("SELECT sha256,payload_bytes,created_at FROM raw_payloads WHERE sha256>? ORDER BY sha256 LIMIT 75",[cursor])
        rows.extend(part)
        assert len(rows)<=5000 and db.metrics["rows_read"]<=5000
        if len(part)<75:break
        assert part[-1]["sha256"]>cursor;cursor=part[-1]["sha256"]
    assert len(rows)==3500 and len({r["sha256"] for r in rows})==3500
    assert sha("".join(f"{r['sha256']}:{r['payload_bytes']}:{r['created_at']}\n" for r in rows).encode())=="19cb46e1f8bb1e3e6349b65ca62d664a5c986bd920a4f47f21b3a73ac69da59a"
    out.mkdir(exist_ok=False)
    c=sqlite.connect(str(out/"bir-raw-history-01.sqlite"))
    c.execute("CREATE TABLE raw_payloads(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL) WITHOUT ROWID")
    for r in rows:
        p=by_hash[("bir-raw-history-01",r["sha256"])]
        assert len(p.encode())==r["payload_bytes"]
        c.execute("INSERT INTO raw_payloads VALUES(?,?,?,?)",(r["sha256"],p,r["payload_bytes"],r["created_at"]))
    c.commit();c.close()
    (out/"packets.json").write_bytes(canonical([{"metadata":m,"packet":json.loads(gzip.decompress(p))} for m,p in packets]))
    print("STAGE29_ARCHIVE_INPUT "+json.dumps({"rows":len(rows),"packets":len(packets),"d1_reads":db.metrics["rows_read"],"d1_writes":db.metrics["rows_written"],"timestamps_verified":True}),flush=True)
if __name__=="__main__":main()
