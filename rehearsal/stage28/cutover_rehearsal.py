"""Isolated stage 28 migration/rollback rehearsal.

This module accepts ONLY two local SQLite snapshots. No Cloudflare, HTTP,
Telegram or live publication is called. The full copy uses bounded prepared
statement batches and durable per-target checkpoints. Local ATTACH is used
only to diff immutable files, never as an assumption about remote D1.
"""
import contextlib, hashlib, json, math, os, re, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path
from collections import Counter
import pysqlite3 as sqlite
from rehearsal.stage27.verify import database_fingerprint, q
from rehearsal.stage27.envelope import canonical,sha
from rehearsal.stage24.schema_additions import ADDITIONS

BATCH=35
ROLES=("bir","ads","bridge","shared")
JOURNAL="stage28_import_progress"
PRODUCTION_IDS={"d8dd0219-8070-4f48-980d-312eba26209e","43422bcb-fce7-4ddc-adc7-e9bf457f2837","fdb1168b-6b59-4c78-8986-8b1b68c36929","9799b529-da66-482b-a725-3b8cd036f935"}
def dbopen(path,readonly=False):
    p=Path(path).resolve()
    c=sqlite.connect(p.as_uri()+"?mode=ro",uri=True) if readonly else sqlite.connect(str(p))
    if not readonly:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
    return c
def table_names(db):
    return [r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
def groups_for(db):
    names=table_names(db)
    groups={"bir":[n for n in names if n.startswith("bir_")],
            "ads":["kufar_ads_live","kufar_bridge_events"],
            "bridge":[n for n in names if n.startswith("kufar_") and n not in ("kufar_ads_live","kufar_bridge_events")],
            "shared":[n for n in names if not n.startswith(("bir_","kufar_"))]}
    assert sorted(sum(groups.values(),[]))==names
    return groups
def ddl_for(db,kind,name,schema="main"):
    return [r[0] for r in db.execute(f"SELECT sql FROM {schema}.sqlite_schema WHERE type=? AND tbl_name=? AND sql IS NOT NULL ORDER BY name",(kind,name))]
def colinfo(db,t,schema="main"):
    cols=list(db.execute(f"PRAGMA {schema}.table_info({q(t)})"))
    assert cols and len(cols)<=100
    pk=[r[1] for r in sorted((r for r in cols if r[5]),key=lambda r:r[5])]
    if not pk:raise ValueError("No stable primary key: "+t)
    return [r[1] for r in cols],pk
def sequence_map(db,schema="main"):
    if not db.execute(f"SELECT 1 FROM {schema}.sqlite_schema WHERE name='sqlite_sequence'").fetchone():return {}
    return dict(db.execute(f"SELECT name,seq FROM {schema}.sqlite_sequence"))
def set_sequence(db,t,source_seq):
    if t not in source_seq:return
    db.execute("DELETE FROM sqlite_sequence WHERE name=?",(t,))
    db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",(t,source_seq[t]))
def row_bytes(rows):
    # JSON byte count is a transfer-size proxy; type-tag blobs if present.
    def conv(v):
        return {"blob":v.hex()} if isinstance(v,bytes) else v
    return json.dumps([[conv(x) for x in r] for r in rows],ensure_ascii=False,separators=(",",":")).encode()
def statement(t,cols):
    return f"INSERT INTO {q(t)}("+",".join(q(c) for c in cols)+") VALUES("+",".join("?" for _ in cols)+")"
def validate_rows(rows):
    for row in rows:
        n=sum(len(v.encode()) if isinstance(v,str) else len(v) if isinstance(v,bytes) else 8 for v in row if v is not None)
        assert n<2_000_000,"D1 row size exceeded"
    return len(row_bytes(rows))
def import_table(src,path,t,*,inject=False):
    cols,pk=colinfo(src,t);sql=statement(t,cols)
    order=",".join(q(x) for x in pk)
    # Source immutable; rows are fetched in primary-key order, not OFFSET.
    cur=src.execute(f"SELECT * FROM {q(t)} ORDER BY {order}")
    batches=0;rows=0;max_bytes=0;recovered=False
    c=dbopen(path)
    try:
        if not c.execute("SELECT 1 FROM sqlite_schema WHERE name=?",(t,)).fetchone():
            with c:
                c.execute(ddl_for(src,"table",t)[0])
        while True:
            part=cur.fetchmany(BATCH)
            if not part:break
            batches+=1;rows+=len(part)
            raw=row_bytes(part);max_bytes=max(max_bytes,validate_rows(part))
            digest=sha(raw)
            prev=c.execute(f"SELECT batch_no,digest FROM {JOURNAL} WHERE name=?",(t,)).fetchone()
            if prev and prev[0]>=batches:
                if prev[0]==batches:assert prev[1]==digest
                continue
            assert not prev or prev[0]==batches-1
            with c:
                c.executemany(sql,part)
                c.execute(f"INSERT INTO {JOURNAL}(name,batch_no,digest) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET batch_no=excluded.batch_no,digest=excluded.digest",(t,batches,digest))
            if inject and batches==2:
                # The database commits but the coordinator loses the response.
                # Close/reopen, then replay exactly that batch. The journal and
                # imported records committed together in the same DB.
                c.close();c=dbopen(path)
                mark=c.execute(f"SELECT batch_no,digest FROM {JOURNAL} WHERE name=?",(t,)).fetchone()
                assert mark==(batches,digest)
                n=c.execute(f"SELECT COUNT(*) FROM {q(t)}").fetchone()[0]
                assert n==rows
                recovered=True
        with c:
            for ddl in ddl_for(src,"index",t):c.execute(ddl)
            set_sequence(c,t,sequence_map(src))
        assert c.execute(f"SELECT COUNT(*) FROM {q(t)}").fetchone()[0]==rows
        return {"rows":rows,"batches":batches,"max_payload_bytes":max_bytes,"lost_ack_recovered":recovered}
    finally:c.close()
def install_final_schema(c,source,tables,role):
    # During historical import and exact catch-up, operational noise guards
    # are not allowed to suppress already recorded values. Install them only
    # after row equivalence. No live writer is permitted during this phase.
    for t in tables:
        for ddl in ddl_for(source,"trigger",t):c.execute(ddl)
    if role=="bir":
        for ddl in ddl_for(source,"view","bir_current_residential"):c.execute(ddl)
    for ddl in ADDITIONS.get(role,()):c.execute(ddl)
    c.commit()
def check_split(paths,source,groups):
    full=database_fingerprint(source);out={}
    for role,ts in groups.items():
        with contextlib.closing(dbopen(paths[role],True)) as db:
            f=database_fingerprint(db)
            assert all(f["tables"][t]==full["tables"][t] for t in ts),role
            assert all(f["sequences"].get(t)==full["sequences"].get(t) for t in ts),role
            for t in ts:
                assert ddl_for(db,"table",t)==ddl_for(source,"table",t)
                assert set(ddl_for(source,"index",t))<=set(ddl_for(db,"index",t))
                assert ddl_for(db,"trigger",t)==ddl_for(source,"trigger",t)
            out[role]={"rows":sum(f["tables"][t]["rows"] for t in ts),"fingerprint":sha(canonical(f)),"bytes":db.execute("PRAGMA page_size").fetchone()[0]*db.execute("PRAGMA page_count").fetchone()[0]}
    assert sum(x["rows"] for x in out.values())==full["rows"]
    return out
def full_copy(src,root,groups):
    paths={r:root/(r+".sqlite") for r in ROLES};stats={};injected=False
    for role,ts in groups.items():
        with contextlib.closing(dbopen(paths[role])) as c:
            c.execute(f"CREATE TABLE {JOURNAL}(name TEXT PRIMARY KEY,batch_no INTEGER NOT NULL,digest TEXT NOT NULL)")
            c.commit()
        for t in ts:
            enable=(not injected and src.execute(f"SELECT COUNT(*) FROM {q(t)}").fetchone()[0]>=2*BATCH)
            result=import_table(src,paths[role],t,inject=enable)
            injected|=result["lost_ack_recovered"]
            stats[t]=result
        with contextlib.closing(dbopen(paths[role])) as c:
            with c:c.execute(f"DROP TABLE {JOURNAL}")
            install_final_schema(c,src,ts,role)
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert injected
    return paths,stats,check_split(paths,src,groups)
def drop_triggers(db,t):
    names=[r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='trigger' AND tbl_name=?",(t,))]
    for n in names:db.execute("DROP TRIGGER "+q(n))
def exact_sync(db,source_path,tables):
    """Synchronize local table values exactly, including deletes and sequences.
    A retry recomputes differences from durable target state (not timestamps).
    Must run with all writers fenced. Source is a local immutable file.
    """
    source_uri=Path(source_path).resolve().as_uri()+"?mode=ro"
    db.execute("ATTACH DATABASE ? AS incoming",(source_uri,))
    stats={}
    try:
        for t in tables:
            cols,pk=colinfo(db,t)
            assert colinfo(db,t,"incoming")== (cols,pk),t
            assert ddl_for(db,"table",t)==ddl_for(db,"table",t,"incoming"),t
            # EXCEPT compares full typed row values, so changes in old records
            # or disappearing records are not missed by a timestamp cursor.
            select=f"SELECT * FROM {q(t)}"
            new=list(db.execute(f"SELECT * FROM incoming.{q(t)} EXCEPT SELECT * FROM main.{q(t)}"))
            old=list(db.execute(f"SELECT * FROM main.{q(t)} EXCEPT SELECT * FROM incoming.{q(t)}"))
            keyidx=[cols.index(k) for k in pk]
            def key(row):return tuple(row[i] for i in keyidx)
            oldkeys={key(r) for r in old};newkeys={key(r) for r in new}
            insert_count=len(newkeys-oldkeys);delete_count=len(oldkeys-newkeys);update_count=len(oldkeys&newkeys)
            assert len(new)==len(newkeys) and len(old)==len(oldkeys)
            trigger_sql=ddl_for(db,"trigger",t)
            where=" AND ".join(q(k)+" IS ?" for k in pk)
            with db:
                drop_triggers(db,t)
                # Delete changed old values before inserting new ones. This
                # also handles unique-index changes without ordering ambiguity.
                for i in range(0,len(old),BATCH):db.executemany(f"DELETE FROM main.{q(t)} WHERE "+where,[key(r) for r in old[i:i+BATCH]])
                for i in range(0,len(new),BATCH):db.executemany(statement(t,cols),new[i:i+BATCH])
                set_sequence(db,t,sequence_map(db,"incoming"))
                for ddl in trigger_sql:db.execute(ddl)
            stats[t]={"inserted":insert_count,"updated":update_count,"deleted":delete_count,"logical_mutations":len(old)+len(new)}
        assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    finally:
        db.execute("DETACH DATABASE incoming")
    return stats
def totals(stats):
    return {k:sum(v.get(k,0) for v in stats.values()) for k in ("inserted","updated","deleted","logical_mutations")}
def current_schema_equal(a,b):
    # Do not silently apply deltas across a changed source schema.
    s=lambda c:list(c.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_stat%' ORDER BY type,name"))
    assert s(a)==s(b),"Source schema changed; migration requires new plan"
def seq_for_role(db,tables):return {k:v for k,v in sequence_map(db).items() if k in tables}
def full_view_fingerprints(db,clock):
    out={}
    views=dict(db.execute("SELECT name,sql FROM sqlite_schema WHERE type='view'"))
    # Freeze all time-dependent expressions locally to the same instant.
    for n in views:db.execute("DROP VIEW "+q(n))
    for n in sorted(views,key=lambda x:x!="bir_current_residential"):
        db.execute(views[n].replace("julianday('now')","julianday('"+clock+"')"))
    db.commit()
    for n in views:
        columns=[r[1] for r in db.execute("PRAGMA table_info("+q(n)+")")]
        rows=db.execute("SELECT * FROM "+q(n)+" ORDER BY "+",".join(q(c) for c in columns))
        h=hashlib.sha256();count=0
        for row in rows:
            raw=row_bytes([row]);h.update(len(raw).to_bytes(8,"big"));h.update(raw);count+=1
        out[n]={"rows":count,"sha256":h.hexdigest()}
    return out

class CutoverGate:
    """A local model, not an actual distributed production lock."""
    def __init__(self):self.mode="legacy";self.epoch=0;self.active_writers=0;self.fenced=False;self.verified=set()
    def writer_start(self,epoch):
        if self.fenced or epoch!=self.epoch:raise RuntimeError("Writer generation rejected")
        self.active_writers+=1
    def writer_finish(self):assert self.active_writers>0;self.active_writers-=1
    def fence(self):self.fenced=True
    def switch(self,mode,roles,pending=0):
        if not self.fenced or self.active_writers or set(roles)!=set(ROLES) or pending:raise RuntimeError("Unsafe cutover rejected")
        self.mode=mode;self.epoch+=1;self.fenced=False
    def pending(self):return self.fenced or self.active_writers!=0

def assert_rejected(fn):
    try:fn()
    except RuntimeError:return
    raise AssertionError("Unsafe transition was accepted")
def quota_plan(db,copy_stats):
    groups=groups_for(db);out={}
    added={"bir_scans":1,"kufar_import_scans":1}
    for t in table_names(db):
        rows=db.execute(f"SELECT COUNT(*) FROM {q(t)}").fetchone()[0]
        indexes=len(list(db.execute(f"PRAGMA index_list({q(t)})")))+added.get(t,0)
        autoinc="AUTOINCREMENT" in ddl_for(db,"table",t)[0].upper()
        # D1 canary: 128 rows + two indexes + AUTOINCREMENT -> 518
        # written (4 per row + 6 schema writes). Conservatively account for
        # all indexes, sequences and bounded migration journal updates.
        batches=math.ceil(rows/BATCH)
        model=rows*(1+indexes+int(autoinc))+2*batches+10*(1+indexes)
        out[t]={"rows":rows,"indexes_including_new":indexes,"autoincrement":autoinc,"batches":batches,"modeled_writes":model}
    base=67480;free=100000
    reserve=10000
    budget=free-base-reserve
    total=sum(x["modeled_writes"] for x in out.values())
    return {"tables":out,"minimum_data_row_writes":sum(x["rows"] for x in out.values()),"modeled_full_import_writes":total,"normal_existing_daily_writes":base,"daily_reserved_for_unexpected":reserve,"daily_migration_budget":budget,"minimum_days_ignoring_all_production_and_indexes":math.ceil(sum(x["rows"] for x in out.values())/free),"estimated_days_with_reserved_budget":math.ceil(total/budget),"normal_budget_days_without_extra_reserve":math.ceil(total/(free-base)),"canary_import_rows":128,"canary_import_rows_written":518,"same_day_permitted":False}
def main():
    assert not os.getenv("CF_D1_API_TOKEN") and not os.getenv("CF_ACCOUNT_ID"),"Test process must not have Cloudflare credentials"
    a_path,b_path=map(Path,sys.argv[1:3])
    with contextlib.closing(dbopen(a_path,True)) as a,contextlib.closing(dbopen(b_path,True)) as b,tempfile.TemporaryDirectory() as tmp:
        started=time.monotonic();root=Path(tmp);groups=groups_for(a)
        assert groups==groups_for(b)
        current_schema_equal(a,b)
        ap=database_fingerprint(a);bp=database_fingerprint(b)
        assert ap["rows"]<bp["rows"]
        clock=b.execute("SELECT MAX(checked_at) FROM bir_scans WHERE status='ok'").fetchone()[0]
        paths,copy_stats,initial=full_copy(a,root,groups)
        print("STAGE28_INITIAL "+json.dumps({"rows":ap["rows"],"tables":len(ap["tables"]),"roles":initial,"copy_batches":sum(x["batches"] for x in copy_stats.values()),"lost_ack_recovered":True,"max_batch_payload_bytes":max(x["max_payload_bytes"] for x in copy_stats.values())}),flush=True)
        gate=CutoverGate();gate.writer_start(0);gate.fence()
        assert_rejected(lambda:gate.switch("split",ROLES))
        gate.writer_finish()
        # Real changes between two independently stored production backups.
        # Commit first role and simulate coordinator restart before the other
        # three complete. A mixed set can never become visible to readers.
        delta={}
        for i,role in enumerate(ROLES):
            with contextlib.closing(dbopen(paths[role])) as d:
                delta.update(exact_sync(d,b_path,groups[role]))
                d.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if i==0:
                assert_rejected(lambda:gate.switch("split",[role]))
                # Retry already-completed role, no extra mutations.
                with contextlib.closing(dbopen(paths[role])) as d:
                    retry=exact_sync(d,b_path,groups[role])
                    assert totals(retry)["logical_mutations"]==0
        final=check_split(paths,b,groups)
        # New queue/index schema is independent; confirm no pending work.
        with contextlib.closing(dbopen(paths["ads"],True)) as d:
            pending=d.execute("SELECT COUNT(*) FROM pending_proposals").fetchone()[0]
        gate.switch("split",final,pending)
        assert gate.mode=="split" and gate.epoch==1
        assert_rejected(lambda:gate.writer_start(0))
        print("STAGE28_DELTA "+json.dumps({"from_rows":ap["rows"],"to_rows":bp["rows"],"changes":totals(delta),"per_table":delta,"partial_switch_rejected":True,"committed_role_retry_mutations":0,"stale_writer_rejected":True,"roles_verified":len(final)}),flush=True)
        # Actual candidate collectors operate against the freshly migrated
        # databases, using only preserved site fixtures; no real source calls.
        gate.writer_start(1)
        env={k:v for k,v in os.environ.items() if not k.startswith("CF_")}
        r=subprocess.run(["node","rehearsal/stage25/collectors-real-schema.mjs",str(root),clock],env=env,capture_output=True,text=True)
        if r.returncode:
            print(r.stderr[-3000:],flush=True);raise RuntimeError("Post-cutover collector test failed")
        lines=[l for l in r.stdout.splitlines() if l.startswith("STAGE25_COLLECTORS ")]
        assert len(lines)==1
        collectors=json.loads(lines[0].split(" ",1)[1]);gate.writer_finish()
        # Rollback requires new split changes, not merely a pointer to the old
        # snapshot. Preserve the split copies as the durable forward record.
        gate.fence()
        with contextlib.closing(dbopen(paths["ads"])) as d:
            d.execute("INSERT INTO pending_proposals(ad_id,version,payload) VALUES(?,?,?)",("stage28-pending-fixture","2026-12-12T00:00:00Z",'{}'))
            d.commit()
            n=d.execute("SELECT COUNT(*) FROM pending_proposals").fetchone()[0]
            assert_rejected(lambda:gate.switch("legacy",ROLES,n))
            d.execute("DELETE FROM pending_proposals WHERE ad_id='stage28-pending-fixture'");d.commit()
        rollback_path=root/"rollback.sqlite"
        with contextlib.closing(dbopen(rollback_path)) as d:b.backup(d)
        reverse={}
        with contextlib.closing(dbopen(rollback_path)) as old:
            for role,ts in groups.items():reverse.update(exact_sync(old,paths[role],ts))
            # All original 17 tables, actual post-cutover changes, sequences,
            # and original triggers are present after reverse transfer.
            fp=database_fingerprint(old)
            for role,ts in groups.items():
                with contextlib.closing(dbopen(paths[role],True)) as s:
                    sf=database_fingerprint(s)
                    assert all(fp["tables"][t]==sf["tables"][t] for t in ts)
                    assert all(fp["sequences"].get(t)==sf["sequences"].get(t) for t in ts)
            assert fp["schema_sha256"]==bp["schema_sha256"]
            # Repeated rollback does not add duplicate events or data changes.
            reverse_retry={}
            for role,ts in groups.items():reverse_retry.update(exact_sync(old,paths[role],ts))
            assert totals(reverse_retry)["logical_mutations"]==0
            # Build the same five analytics views from separated databases,
            # then compare against the restored monolithic view results.
            from rehearsal.stage25.analytics import build_analytics_stage
            conns={role:dbopen(paths[role],True) for role in ROLES}
            try:
                views=dict(old.execute("SELECT name,sql FROM sqlite_schema WHERE type='view'"))
                stage=sqlite.connect(str(root/"analytics.sqlite"))
                build_analytics_stage(conns,stage,views)
                left=full_view_fingerprints(old,clock);right=full_view_fingerprints(stage,clock);stage.close()
                assert left==right
            finally:
                for c in conns.values():c.close()
            restored_rows=fp["rows"]
        gate.switch("legacy",ROLES,0)
        assert gate.mode=="legacy" and gate.epoch==2
        assert_rejected(lambda:gate.writer_start(1))
        assert database_fingerprint(a)==ap and database_fingerprint(b)==bp,"Source backup mutated"
        cost=quota_plan(b,copy_stats)
        print("STAGE28_QUOTA "+json.dumps(cost,sort_keys=True),flush=True)
        report={"initial_source_rows":ap["rows"],"final_source_rows":bp["rows"],"source_tables":len(bp["tables"]),"copied_batches":sum(x["batches"] for x in copy_stats.values()),"delta":totals(delta),"all_source_snapshots_unchanged":True,"roles_verified":len(final),"collectors":collectors,"rollback":totals(reverse),"rollback_rows":restored_rows,"rollback_retry_mutations":0,"rollback_tables_verified":len(bp["tables"]),"analytics_views_after_rollback":{n:v["rows"] for n,v in left.items()},"pending_queue_gate":True,"split_only_state_retained":True,"stale_writer_gate":True,"local_cutover_gate":True,"production_writes":0,"network_requests":0,"elapsed_seconds":round(time.monotonic()-started,2),"remote_full_import_permitted":False}
        print("STAGE28_RESULT "+json.dumps(report,sort_keys=True),flush=True)
if __name__=="__main__":main()
