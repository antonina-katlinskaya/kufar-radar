"""Resumable, CAS-guarded byte-exact compression of Radar raw payloads only.

No deletion, no schema changes, no modification of business fields. Requires
an independently restored encrypted backup and the deployed transparent reader.
"""
import json, os, sys, time
from datetime import datetime, timezone
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from radar.radar_raw_storage import RADAR_DATABASE, pack_text, unpack_text
import bir_compact_copy_bootstrap as b

TABLES=("kufar_ads","kufar_versions","bir_objects","bir_versions")
BASE=b.ROOT+"/accounts/"+b.ACCOUNT+"/d1/database/"+RADAR_DATABASE
METER={"reads":0,"writes":0}

def request(suffix="",body=None):
    out=b.request(BASE+suffix,os.environ["CF_D1_API_TOKEN"],body)
    if not out.get("success"):raise RuntimeError("Radar D1 request failed")
    return out["result"]

def sql(statement,params=()):
    out=request("/query",{"sql":statement,"params":list(params)})
    assert len(out)==1 and out[0]["success"]
    meter(out[0])
    return out[0]

def meter(result):
    meta=result["meta"]
    METER["reads"]+=int(meta["rows_read"])
    METER["writes"]+=int(meta["rows_written"])

def batch(statements):
    out=request("/query",{"batch":[{"sql":s,"params":list(p)} for s,p in statements]})
    assert len(out)==len(statements) and all(r["success"] for r in out)
    for r in out:meter(r)
    return out

def allowed(reads=0,writes=0):
    if not b.paid_window(datetime.now(timezone.utc)):
        return False
    b.READ_BUDGET=METER["reads"]+reads+2000
    b.WRITE_BUDGET=METER["writes"]+writes+500
    return b.quota()

def get_size():
    obj=request()
    assert obj["uuid"]==RADAR_DATABASE and obj["name"]=="kufar-radar"
    return int(obj["file_size"])

def cursor(table):
    key="radar_raw_compact_v1:"+table
    got=sql("SELECT value FROM state WHERE key=?",(key,))["results"]
    if not got:
        sql("INSERT INTO state(key,value,updated_at) VALUES(?,'0',CURRENT_TIMESTAMP) ON CONFLICT(key) DO NOTHING",(key,))
        got=sql("SELECT value FROM state WHERE key=?",(key,))["results"]
    assert len(got)==1
    value=got[0]["value"]
    assert value=="done" or (isinstance(value,str) and value.isdecimal())
    return key,value

def checkpoint(key,previous,next_value):
    changed=sql("UPDATE state SET value=?,updated_at=CURRENT_TIMESTAMP WHERE key=? AND value=?",(str(next_value),key,previous))
    assert changed["meta"]["changes"]==1

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    assert os.environ.get("RADAR_VERIFIED_BACKUP")=="1" and os.environ.get("RADAR_READER_VERIFIED")=="1"
    limit=int(os.environ["RADAR_RAW_MAX_ROWS"])
    assert 1<=limit<=20_000
    before=get_size()
    if not allowed(2000,500):
        print("RADAR_RAW_COMPACTION quota stop before mutation",flush=True);return
    assert not sql("SELECT name FROM sqlite_schema WHERE type='trigger' AND tbl_name IN ('kufar_ads','kufar_versions','bir_objects','bir_versions','state')")["results"],"Unexpected production triggers"
    examined=changed=saved=skipped=invalid=0
    tables={}
    for table in TABLES:
        key,pos=cursor(table)
        if pos=="done":
            tables[table]="done";continue
        while examined<limit:
            if not allowed(2000,500):break
            n=min(100,limit-examined)
            page=sql("SELECT rowid AS rid,raw_json FROM "+table+" WHERE rowid>? ORDER BY rowid LIMIT ?",(int(pos),n))["results"]
            if not page:
                checkpoint(key,pos,"done");pos="done";break
            updates=[]
            for row in page:
                raw=row["raw_json"]
                try:packed=pack_text(raw)
                except json.JSONDecodeError:
                    invalid+=1;continue
                if packed!=raw:
                    assert unpack_text(packed)==raw
                    updates.append((row["rid"],raw,packed))
            for i in range(0,len(updates),20):
                group=updates[i:i+20]
                if not allowed(1000,2*len(group)+20):
                    # No checkpoint; rerun safely on the already-compressed prefix.
                    return report("quota_stop",before,examined,changed,saved,skipped,invalid,tables)
                results=batch([("UPDATE "+table+" SET raw_json=? WHERE rowid=? AND raw_json=?",(packed,rid,raw)) for rid,raw,packed in group])
                committed=[]
                for entry,result in zip(group,results,strict=True):
                    nchanged=result["meta"]["changes"]
                    assert nchanged in (0,1)
                    if nchanged:committed.append(entry)
                    else:skipped+=1
                time.sleep(0.75)  # Yield resources to the production Radar.
                if committed:
                    marks=",".join("?" for _ in committed)
                    got={r["rid"]:r["raw_json"] for r in sql("SELECT rowid AS rid,raw_json FROM "+table+" WHERE rowid IN ("+marks+")",[r[0] for r in committed])["results"]}
                    for rid,raw,packed in committed:
                        assert got.get(rid)==packed and unpack_text(got[rid])==raw,"Committed payload differs; do not checkpoint"
                        changed+=1;saved+=len(raw.encode("utf-8"))-len(packed.encode("utf-8"))
            next_pos=str(page[-1]["rid"])
            checkpoint(key,pos,next_pos);pos=next_pos
            examined+=len(page)
            time.sleep(0.5)
            if examined%1000==0:print("RADAR_RAW_PROGRESS",json.dumps({"table":table,"examined":examined,"compressed":changed,"bytes_saved":saved,"size":get_size(),"usage":METER}),flush=True)
            assert get_size()<510_000_000,"Unexpected database growth: stop"
        tables[table]=pos
        if pos!="done":break
    status="complete" if len(tables)==len(TABLES) and all(v=="done" for v in tables.values()) else "batch_limit"
    report(status,before,examined,changed,saved,skipped,invalid,tables)

def report(status,before,examined,changed,saved,skipped,invalid,tables):
    out={"status":status,"db":RADAR_DATABASE,"before":before,"after":get_size(),"examined":examined,"compressed_and_verified":changed,"logical_raw_bytes_saved":saved,"concurrent_skips":skipped,"invalid_json_unchanged":invalid,"table_cursors":tables,"usage":METER.copy(),"deletions":0}
    Path("radar-raw-compaction-report.json").write_text(json.dumps(out,indent=2))
    print("RADAR_RAW_COMPACTION",json.dumps(out),flush=True)
if __name__=="__main__":main()
