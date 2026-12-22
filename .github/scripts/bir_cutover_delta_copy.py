"""Catch up the isolated candidate from its prior verified snapshot to the fresh cutover preflight.

Only candidate D1 mutations, no source changes, no triggers or cutover.
Restartable ledger with pending readback; deterministic snapshot identity.
"""
import json,os,tempfile
from pathlib import Path
from datetime import datetime,timezone
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_copy_continue as c
import bir_live_delta_plan as d

BASE_SHA=d.NEW_SHA
FRESH_SHA="b89009b51aba9427407fb24bb3fcba9cb6346f8623404c4c18156d5d2358b86c"
LEDGER="bir_cutover_delta_progress"
DDL="CREATE TABLE bir_cutover_delta_progress(batch_id INTEGER PRIMARY KEY,table_name TEXT NOT NULL,digest TEXT NOT NULL,source_sha256 TEXT NOT NULL,target_sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,verified INTEGER NOT NULL CHECK(verified IN(0,1)))"
CHUNK=256
COLS=("batch_id","table_name","digest","source_sha256","target_sha256","row_count","verified")
ARCHIVES={"kufar_profiles":240622,"kufar_ads_live":12519}

def select_columns(alias,cols):
    return ",".join(alias+"."+p.q(k) for k in cols)
def plan(old,fresh):
    changes=[]
    metadata={}
    for typ,t,_,_ in p.schema(old):
        if typ!="table":continue
        info=d.table_diff(old,fresh,t)
        assert not info.get("schema_changed") and not info["missing_in_new"]
        assert info["rowid_moved"]==0 or t=="service_state"
        fields,keys,fp,nidx=p.shape(old,t)
        assert "rowid" in fp
        name=p.q(t)
        join=" AND ".join("o."+p.q(k)+" IS n."+p.q(k) for k in info["keys"])
        cond=" OR ".join("(o."+p.q(k)+" IS NOT n."+p.q(k)+" OR typeof(o."+p.q(k)+")<>typeof(n."+p.q(k)+"))" for k in fp)
        src_fields=select_columns("n",fields)
        full_new=list(old.execute("SELECT "+src_fields+","+select_columns("n",fp)+" FROM fresh."+name+" n LEFT JOIN main."+name+" o ON "+join+" WHERE o.rowid IS NULL ORDER BY n.rowid"))
        updates=list(old.execute("SELECT "+src_fields+","+select_columns("n",fp)+","+select_columns("o",fp)+" FROM fresh."+name+" n JOIN main."+name+" o ON "+join+" WHERE "+cond+" ORDER BY n.rowid"))
        assert len(full_new)==info["inserted"]
        assert len(updates)>=info["changed"] and len(updates)<=info["changed"]+info["rowid_moved"]
        metadata[t]=info
        def split(row):
            return tuple(row[:len(fields)]),tuple(row[len(fields):len(fields)+len(fp)]),tuple(row[len(fields)+len(fp):])
        if t=="service_state" and info["rowid_moved"]:
            old_values=list(p.ordered(old,t,fp,["rowid"]))
            new_values=list(p.ordered(fresh,t,fp,["rowid"]))
            writable=list(p.ordered(fresh,t,fields,["rowid"]))
            lines=["DELETE FROM "+name]+c.insert_lines(t,fields,writable)
            changes.append((t,fp,lines,old_values,new_values,4*len(new_values)*(1+nidx)+50,True))
            continue
        inserts=[split(r) for r in full_new]
        changed=[split(r) for r in updates]
        for group,is_insert in ((inserts,True),(changed,False)):
            for off in range(0,len(group),CHUNK):
                batch=group[off:off+CHUNK]
                expected=[r[1] for r in batch]
                prior=[] if is_insert else [r[2] for r in batch]
                if is_insert:
                    lines=c.insert_lines(t,fields,[r[0] for r in batch])
                else:
                    lines=[]
                    for vals,new,prev in batch:
                        rid=prev[fp.index("rowid")]
                        assert rid==new[fp.index("rowid")]
                        assignments=",".join(p.q(k)+"="+p.literal(v) for k,v in zip(fields,vals) if k!="rowid" and k not in info["keys"])
                        assert assignments
                        lines.append("UPDATE "+name+" SET "+assignments+" WHERE rowid="+str(rid))
                    assert all(len(x.encode())<p.MAX_SQL_BYTES for x in lines)
                changes.append((t,fp,lines,prior,expected,len(batch)*(2+2*nidx)+5,False))
    return changes,metadata

def verify(batch,after):
    t,fp,lines,prior,expected,cost,whole=batch
    match=expected if after else prior
    keys=[r[fp.index("rowid")] for r in expected]
    names=["c"+str(i) for i in range(len(fp))]
    cols=",".join(p.q(col)+" AS "+p.q(alias) for col,alias in zip(fp,names))
    prefix="SELECT "+cols+" FROM "+p.q(t)
    if whole:
        rows=b.query(prefix+" ORDER BY rowid")["results"]
        got=[tuple(r[k] for k in names) for r in rows]
    else:
        got=[]
        for pos in range(0,len(keys),40):
            ids=keys[pos:pos+40]
            rows=b.query(prefix+" WHERE rowid IN ("+",".join("?" for _ in ids)+") ORDER BY rowid",ids)["results"]
            got.extend(tuple(r[k] for k in names) for r in rows)
    assert got==match, "Candidate delta row mismatch: "+t

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    target=b.api()
    assert target["uuid"]==b.TARGET and target["name"]==b.TARGET_NAME and target["file_size"]<450_000_000
    # Remote query and import are bound only to the isolated candidate.
    b.query=c.metered_query;b.import_native=c.metered_import
    if not b.paid_window(datetime.now(timezone.utc)) or not c.allowed(0,50000):return
    with tempfile.TemporaryDirectory() as tmp:
        old=d.restore("old/bir-backup.enc",Path(tmp)/"old.sqlite",BASE_SHA)
        fresh=d.restore("fresh/bir-backup.enc",Path(tmp)/"fresh.sqlite",FRESH_SHA)
        old.execute("ATTACH DATABASE ? AS fresh",(str(Path(tmp)/"fresh.sqlite"),))
        preflight=json.loads(Path("preflight/bir-cutover-preflight.json").read_text())
        assert preflight["status"]=="fresh_delta_inventory_verified"
        assert preflight["baseline_sha256"]==BASE_SHA and preflight["fresh_export_sha256"]==FRESH_SHA
        assert preflight["production_writes"]==preflight["candidate_writes"]==0
        assert all(v==0 for v in preflight["archive_impact"].values()),"Archive change requires special catch-up"
        prior_report=json.loads(Path("prior/bir-live-delta-report.json").read_text())
        assert prior_report["status"]=="delta_verified" and prior_report["synced_export_sha256"]==BASE_SHA
        assert prior_report["verified_batches"]==prior_report["total_batches"]
        old_schema={(typ,n):ddl for typ,n,_,ddl in p.schema(old)}
        new_schema={(typ,n):ddl for typ,n,_,ddl in p.schema(fresh)}
        assert old_schema==new_schema
        changes,metadata=plan(old,fresh)
        assert sum(v["old_rows"] for v in metadata.values())==632716
        assert sum(v["new_rows"] for v in metadata.values())==636797
        assert metadata=={v["table"]:v for v in preflight["tables"]}
        assert sum(v["inserted"]+v["changed"] for v in metadata.values())==6151
        assert len(changes)<250
        objects={(typ,n,table) for typ,n,table,_ in p.schema(old) if typ in ("table","index")}
        import bir_ads_packed_candidate_copy as a
        from bir_compact_hot_copy import LEDGER as HOT
        required=objects|c.ARCHIVE_OBJECTS|c.BUCKET_OBJECTS|{("table",t,t) for t in a.DDL}|{("table",HOT,HOT),("table","bir_compact_copy_progress","bir_compact_copy_progress")}
        remote={(r["type"],r["name"],r["tbl_name"]) for r in b.query("SELECT type,name,tbl_name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV'")["results"]}
        ledger_obj=("table",LEDGER,LEDGER)
        assert remote in (required|{("table","bir_live_delta_progress","bir_live_delta_progress")},required|{("table","bir_live_delta_progress","bir_live_delta_progress"),ledger_obj})
        def mark(i,verified):
            t,fp,lines,prior,expected,cost,whole=changes[i]
            return (i,t,b.sha(b.sql_bytes(lines)),BASE_SHA,FRESH_SHA,len(expected),verified)
        def marks():
            return [tuple(r[k] for k in COLS) for r in b.query("SELECT "+",".join(COLS)+" FROM "+LEDGER+" ORDER BY batch_id")["results"]]
        if ledger_obj not in remote:
            # The immutable snapshot was independently verified by the last transfer.
            assert int(target["file_size"])==306425856,"Unexpected candidate baseline size"
            for t,info in metadata.items():
                assert b.query("SELECT COUNT(*) AS n FROM "+p.q(t))["results"]==[{"n":info["old_rows"]-ARCHIVES.get(t,0)}]
            assert c.allowed(30,10000)
            b.import_native(b.sql_bytes([DDL]))
        current=marks()
        assert len(current)<=len(changes) and all(r in (mark(i,0),mark(i,1)) for i,r in enumerate(current)) and all(r[-1]==1 for r in current[:-1])
        status="batch_limit"
        for _ in range(128):
            pending=bool(current and current[-1][-1]==0)
            i=len(current)-int(pending)
            if i==len(changes):status="delta_verified";break
            batch=changes[i]
            if not c.allowed(2 if pending else batch[5]+2,30000):status="quota_stop";break
            if not pending:
                verify(batch,False)
                if not c.allowed(batch[5]+2,30000):status="quota_stop";break
                meta=b.import_native(b.sql_bytes(batch[2]+["INSERT INTO "+LEDGER+" VALUES("+",".join(map(p.literal,mark(i,0)))+")"]))
                assert meta["rows_written"]<=batch[5]+1,"Unexpected cost, resume pending verification"
                current.append(mark(i,0))
                assert marks()==current
            verify(batch,True)
            ack=b.query("UPDATE "+LEDGER+" SET verified=1 WHERE batch_id=? AND verified=0",(i,))
            assert ack["meta"]["changes"]==1
            current[i]=mark(i,1)
            assert marks()==current
            assert b.api()["file_size"]<450_000_000
            if (i+1)%10==0:print("BIR_DELTA_PROGRESS",i+1,len(changes),c.METER,flush=True)
        if len(current)==len(changes) and all(r[-1] for r in current):
            if c.allowed(1000,sum(v["new_rows"] for v in metadata.values())+10000):
                for t,info in metadata.items():
                    assert b.query("SELECT COUNT(*) AS n FROM "+p.q(t))["results"]==[{"n":info["new_rows"]-ARCHIVES.get(t,0)}]
                status="delta_verified"
            else:status="final_count_audit_deferred"
        out={"status":status,"baseline_run":50986594555,"synced_export_run":51157937826,"synced_export_sha256":FRESH_SHA,"verified_batches":sum(1 for r in current if r[-1]),"total_batches":len(changes),"verified_changed_or_inserted_rows":sum(r[5] for r in current if r[-1]),"latest_logical_rows":sum(v["new_rows"] for v in metadata.values()),"candidate_size":b.api()["file_size"],"candidate_usage":c.METER,"production_writes":0,"cutover":"not_performed"}
        Path("bir-cutover-delta-report.json").write_text(json.dumps(out,indent=2))
        print("BIR_CUTOVER_DELTA",json.dumps(out),flush=True)
        old.close();fresh.close()
if __name__=="__main__":main()
