"""Fill only hot rows after verified compact profiles and cold ads.
Run on isolated candidate, never on production. Exact immutable backup and
readback of each quota-bounded batch; bulky historical tables remain deferred.
"""
import json, os
from datetime import datetime, timezone
from pathlib import Path
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_copy_continue as c
import bir_ads_packed_candidate_copy as a
from bir_ads_packed_model import load_snapshot

LEDGER="bir_compact_hot_progress"
DDL="CREATE TABLE bir_compact_hot_progress(batch_id INTEGER PRIMARY KEY,table_name TEXT NOT NULL,batch_sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,source_sha256 TEXT NOT NULL,verified INTEGER NOT NULL CHECK(verified IN(0,1)))"
CHUNK=256
def report(status,**kw):
    out=dict(status=status,production_reads=0,production_writes=0,candidate_usage=c.METER.copy(),**kw)
    print("COMPACT_HOT_COPY",json.dumps(out),flush=True)
    Path("compact-hot-copy-report.json").write_text(json.dumps(out,indent=2))
def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT
    assert os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    target=b.api()
    assert target["uuid"]==b.TARGET and target["name"]==b.TARGET_NAME and target["file_size"]<450_000_000
    b.query=c.metered_query;b.import_native=c.metered_import
    if not c.allowed(0,80000):return report("quota_stop_before_restore")
    src,manifest,_=load_snapshot()
    _,_,_,objects,_=b.prepare(src,manifest)
    existing={(r["type"],r["name"],r["tbl_name"]) for r in b.query("SELECT type,name,tbl_name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV'")["results"]}
    expected=objects|c.ARCHIVE_OBJECTS|c.BUCKET_OBJECTS|{("table",t,t) for t in a.DDL}
    assert existing==expected or existing==expected|{("table",LEDGER,LEDGER)}
    c.verify_archive_inventory()
    direct=c.read_marks();c.inventory(direct)
    grouped=c.marks();c.bucket_inventory(grouped,sum(r["row_count"] for r in direct))
    profile_parts,profiles,archived=c.profile_plan(src,manifest,direct,grouped)
    assert archived==240622
    legacy=[x for x in manifest["parts"] if x["stage"]=="data" and x["table"]!=c.PROFILE]+profile_parts
    ordinary=c.read_ledger()
    sums=c.validate_ledger(ordinary,legacy,[x["table"] for x in manifest["tables"]])
    assert sums[c.PROFILE]==1600 and sums[c.ADS]==a.PREFIX
    af,ak,ap,an=p.shape(src,c.ADS)
    ads=list(p.ordered(src,c.ADS,af,ak))
    packed,cold,hot=a.make_plan(ads,af)
    packed_batches=[packed[i:i+a.BATCH] for i in range(0,len(packed),a.BATCH)]
    packed_cols=("batch_id","source_sha256","batch_sha256","block_count","index_count","ad_count","verified")
    got=b.query("SELECT "+",".join(packed_cols)+" FROM "+a.LEDGER+" ORDER BY batch_id")["results"]
    assert [tuple(r[k] for k in packed_cols) for r in got]==[a.descriptor(i,batch,1) for i,batch in enumerate(packed_batches)]
    assert cold==12519 and hot==13978
    assert b.query("SELECT COUNT(*) AS n,COALESCE(SUM(row_count),0) AS ads FROM "+a.BLOCK)["results"]==[{"n":1393,"ads":cold}]
    assert b.query("SELECT COUNT(*) AS n,COALESCE(SUM(archived_count),0) AS ads FROM "+a.INDEX)["results"]==[{"n":18,"ads":cold}]
    pf,pk,pp,pn=p.shape(src,c.PROFILE)
    assert af==ap and pf==pp
    pending_profiles=[r for part in profile_parts[1:] for r in profiles[part["part"]]]
    pending_ads=[r for r in ads[a.PREFIX:] if r[af.index("present")]==1]
    assert len(pending_profiles)==5647 and len(pending_ads)==13978
    src.close()
    # Copy hot profiles first; then active ads. Keep each snapshot row's original rowid.
    batches=[]
    for table,fields,keys,nidx,rows in ((c.PROFILE,pf,pk,pn,pending_profiles),(c.ADS,af,ak,an,pending_ads)):
        for start in range(0,len(rows),CHUNK):
            part=rows[start:start+CHUNK]
            lines=c.insert_lines(table,fields,part)
            prepared=(table,keys,fields,lines,part)
            batches.append((prepared,len(part)*(1+nidx)))
    def mark(i,verified):
        prepared,_=batches[i]
        return (i,prepared[0],b.sha(b.sql_bytes(prepared[3])),len(prepared[4]),b.SOURCE_HASH,verified)
    cols=("batch_id","table_name","batch_sha256","row_count","source_sha256","verified")
    def marks():
        return [tuple(r[k] for k in cols) for r in b.query("SELECT "+",".join(cols)+" FROM "+LEDGER+" ORDER BY batch_id")["results"]]
    if ("table",LEDGER,LEDGER) not in existing:
        if not c.allowed(30,2000):return report("quota_stop_before_schema")
        b.import_native(b.sql_bytes([DDL]))
    progress=marks()
    assert len(progress)<=len(batches) and all(r in (mark(i,0),mark(i,1)) for i,r in enumerate(progress)) and all(r[-1]==1 for r in progress[:-1])
    def inventory():
        for table,base in ((c.PROFILE,1600),(c.ADS,a.PREFIX)):
            n=base+sum(r[3] for r in progress if r[1]==table)
            assert b.query("SELECT COUNT(*) AS n FROM "+table)["results"]==[{"n":n}]
    inventory()
    state="batch_limit";completed=0
    max_batches=96 if b.paid_window(datetime.now(timezone.utc)) else 12
    for _ in range(max_batches):
        pending=bool(progress and progress[-1][-1]==0);i=len(progress)-int(pending)
        if i==len(batches):state="hot_snapshot_rows_verified";break
        prepared,cost=batches[i]
        if not c.allowed(2 if pending else cost+2,70000):state="quota_stop";break
        if not pending:
            c.verify_range(prepared,empty=True)
            if not c.allowed(cost+2,70000):state="quota_stop";break
            sql=prepared[3]+["INSERT INTO "+LEDGER+" VALUES("+",".join(map(p.literal,mark(i,0)))+")"]
            meta=b.import_native(b.sql_bytes(sql))
            assert meta["rows_written"]<=cost+1,"Write cost exceeded; pending readback required"
            progress.append(mark(i,0));assert marks()==progress
        c.verify_range(prepared)
        ack=b.query("UPDATE "+LEDGER+" SET verified=1 WHERE batch_id=? AND verified=0",(i,))
        assert ack["meta"]["changes"]==1
        progress[i]=mark(i,1);assert marks()==progress
        completed+=1
        assert b.api()["file_size"]<450_000_000
    inventory()
    if len(progress)==len(batches) and all(r[-1]==1 for r in progress):state="hot_snapshot_rows_verified"
    nprof=sum(r[3] for r in progress if r[1]==c.PROFILE and r[-1]==1)
    nads=sum(r[3] for r in progress if r[1]==c.ADS and r[-1]==1)
    report(state,verified_hot_profiles=nprof,remaining_hot_profiles=len(pending_profiles)-nprof,
           verified_active_ads=nads,remaining_active_ads=len(pending_ads)-nads,new_verified_batches=completed,
           total_hot_profiles=len(pending_profiles),total_active_ads=len(pending_ads),candidate_size=b.api()["file_size"],
           deferred="historical events, scans, matching and state tables; live catch-up and cutover not started")
if __name__=="__main__":main()
