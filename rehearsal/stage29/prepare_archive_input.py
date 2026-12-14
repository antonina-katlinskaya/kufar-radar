"""Recover pinned historical packets and verify exact archive metadata.
This preparation step is intentionally separate from offline checkpoint tests.
Only one existing archive is consulted, read-only, with a fixed 5,000-row cap.
"""
import json,os,sys,gzip
from pathlib import Path
from rehearsal.stage27.envelope import legacy_decrypt,sha,canonical
from rehearsal.stage27.verify import verify_packets
from rehearsal.stage28.d1_overlay_transport import D1Rest
BASELINE_PACKET_COUNT=18
BASELINE_ROWS=3500
BASELINE_METADATA_SHA="19cb46e1f8bb1e3e6349b65ca62d664a5c986bd920a4f47f21b3a73ac69da59a"
ARCHIVE="bir-raw-history-01"
def row_digest(rows):
    return sha("".join(f"{r['sha256']}:{r['payload_bytes']}:{r['created_at']}\n" for r in rows).encode())

def verify_inventory_rows(rows,base_payloads,all_payloads,extension_stamps,base_digest=BASELINE_METADATA_SHA):
    # Append-only extension may never change any historically pinned row.
    # Every current row must have exactly one authenticated payload hash.
    assert len(rows)<=5000 and len({r["sha256"] for r in rows})==len(rows)
    assert [r["sha256"] for r in rows]==sorted(r["sha256"] for r in rows)
    assert {a for a,h in all_payloads}=={ARCHIVE}
    assert set(base_payloads)<=set(all_payloads)
    assert {(ARCHIVE,r["sha256"]) for r in rows}==set(all_payloads)
    original=[r for r in rows if (ARCHIVE,r["sha256"]) in base_payloads]
    assert len(original)==len(base_payloads) and row_digest(original)==base_digest
    for r in rows:
        key=(ARCHIVE,r["sha256"]);payload=all_payloads[key]
        assert len(payload.encode())==r["payload_bytes"] and sha(payload.encode())==r["sha256"]
        if key not in base_payloads:
            assert r["created_at"] in extension_stamps.get(key,())
    return {"original":len(original),"additional":len(rows)-len(original)}

def read_inventory(db):
    # At most 5,000 rows, including the final partial page. The old fixed
    # 60-page loop silently stopped at 4,500, below the authorized cap.
    rows=[];cursor="";cap=5000;page=75
    for _ in range((cap+page-1)//page+1):
        part=db.query("SELECT sha256,payload_bytes,created_at FROM raw_payloads WHERE sha256>? ORDER BY sha256 LIMIT 75",[cursor])
        rows.extend(part)
        assert len(rows)<=cap and db.metrics["rows_read"]<=cap,"Archive read cap exceeded"
        if len(part)<page:return rows
        assert part[-1]["sha256"]>cursor,"Archive cursor stalled"
        cursor=part[-1]["sha256"]
    raise RuntimeError("Archive pagination incomplete")

def main():
    import pysqlite3 as sqlite
    source,out=map(Path,sys.argv[1:3])
    token=os.environ.pop("CF_D1_API_TOKEN");account=os.environ.pop("CF_ACCOUNT_ID")
    inv=json.loads(Path("rehearsal/stage27/legacy_inventory.json").read_text())
    base=[x for x in inv if x["tag"]=="bir-payload-2026-12"]
    extra=json.loads(Path("rehearsal/stage29/archive_extension_inventory.json").read_text())
    # Only explicitly reviewed, full-hash-pinned additions are accepted.
    assert isinstance(extra,list) and len(extra)<=30
    import re
    from datetime import datetime
    for item in extra:
        assert set(item)=={"tag","name","bytes","sha256"}
        assert item["tag"]=="bir-payload-2026-12" and type(item["bytes"]) is int and 0<item["bytes"]<=10_000_000
        assert re.fullmatch(r"[0-9a-f]{64}",item["sha256"])
        assert re.fullmatch(r"payload-[0-9]{8}T[0-9]{6}Z-"+item["sha256"][:16]+r"\.enc",item["name"])
    assert len({x["name"] for x in base+extra})==len(base+extra)
    # Reject unexpected ciphertext rather than silently leaving new data out.
    assert {p.name for p in source.glob("*.enc")}=={x["name"] for x in base+extra}
    packets=[];stamps={}
    for item in base+extra:
        raw=(source/item["name"]).read_bytes()
        assert len(raw)==item["bytes"] and sha(raw)==item["sha256"]
        kind,payload=legacy_decrypt(raw,token);assert kind=="payload-packet"
        packets.append(({"kind":kind,"legacy_tag":item["tag"],"legacy_name":item["name"],"legacy_sha256":item["sha256"],"format":"json-gzip"},payload))
        if item in extra:
            packet=json.loads(gzip.decompress(payload))
            assert packet["archive"]==ARCHIVE and 1<=len(packet["entries"])<=200
            stamp=packet["created"];dt=datetime.fromisoformat(stamp)
            assert dt.utcoffset() is not None and dt.utcoffset().total_seconds()==0
            for e in packet["entries"]:stamps.setdefault((ARCHIVE,e["sha256"]),set()).add(stamp)
    _,old_hash,old_report=verify_packets(packets[:len(base)])
    assert len(base)==BASELINE_PACKET_COUNT and old_report["unique_payloads"]==BASELINE_ROWS
    _,by_hash,report=verify_packets(packets)
    assert BASELINE_ROWS<=report["unique_payloads"]<=5000
    i="fdb1168b-6b59-4c78-8986-8b1b68c36929"
    db=D1Rest(account,token,i,readonly=True,expected_name="bir-raw-history-01",allowed_ids={i})
    rows=read_inventory(db)
    verified=verify_inventory_rows(rows,old_hash,by_hash,stamps)
    out.mkdir(exist_ok=False)
    c=sqlite.connect(str(out/"bir-raw-history-01.sqlite"))
    c.execute("CREATE TABLE raw_payloads(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL) WITHOUT ROWID")
    for r in rows:
        p=by_hash[("bir-raw-history-01",r["sha256"])]
        assert len(p.encode())==r["payload_bytes"]
        c.execute("INSERT INTO raw_payloads VALUES(?,?,?,?)",(r["sha256"],p,r["payload_bytes"],r["created_at"]))
    c.commit();c.close()
    (out/"packets.json").write_bytes(canonical([{"metadata":m,"packet":json.loads(gzip.decompress(p))} for m,p in packets]))
    print("STAGE29_ARCHIVE_INPUT "+json.dumps({"rows":len(rows),"packets":len(packets),"d1_reads":db.metrics["rows_read"],"d1_writes":db.metrics["rows_written"],"timestamps_verified":True,"original_rows":verified["original"],"additional_rows":verified["additional"]}),flush=True)
if __name__=="__main__":main()
