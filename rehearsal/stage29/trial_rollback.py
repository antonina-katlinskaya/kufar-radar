"""Bounded trial rollback, rehearsal only. Preserve the sealed source until
all delta records and sequences are reconciled. Never accept a remote client.
The production coordinator must separately fence every writer and retain an
independent checkpoint. A partial failure leaves the source sealed.
"""
import json, sqlite3
import pysqlite3
from rehearsal.stage28.overlay_runtime import APPEND,ROLES,LocalDB,ident,tomb,upsert_sql
from rehearsal.stage29.runtime_entry import ORIGINAL,schema_metadata
from rehearsal.stage29.baseline_freeze import verify,guard_definitions,SEAL
from rehearsal.stage29.d1_cutover_gate import RemoteGate

MAX_ROWS=10000
MAX_STATEMENTS=80
MAX_BYTES=2_000_000
def require(ok,message):
    if not ok:raise RuntimeError(message)
def local_only(db):
    require(isinstance(db,LocalDB) and isinstance(getattr(db,"c",None),(sqlite3.Connection,pysqlite3.Connection)),"Local rehearsal only")
def key_where(m):
    return " AND ".join(ident(k)+" IS ?" for k in m["pk"])
def key(m,row):
    return [row[k] for k in m["pk"]]
def get(db,t,m,k):
    rows=db.query("SELECT * FROM "+ident(t)+" WHERE "+key_where(m),k)
    require(len(rows)<=1,"Duplicate primary key")
    return rows[0] if rows else None
def closed(clients,cfg):
    require(RemoteGate(clients["shared"]).state()==({"mode":"overlay","epoch":cfg["epoch"],"closed":1},[]),"Overlay must be closed with no owners")
    require(clients["shared"].query("SELECT run_id FROM stage29_tick_runs WHERE state='running' LIMIT 1")==[],"Unresolved tick")
    require(clients["ads"].query("SELECT ad_id FROM pending_proposals LIMIT 1")==[],"Unresolved proposal queue")
    for r in ROLES:
        require(clients[r].query("SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1")==[{"role":r,"cut_id":cfg["cut_id"],"schema_digest":cfg["schema_digest"]}],"Delta identity differs")

def plan(clients,cfg,meta):
    for db in clients.values():local_only(db)
    closed(clients,cfg)
    base=clients["baseline"]
    require(verify(base,ORIGINAL)[0]["cut_id"]==cfg["cut_id"],"Wrong baseline")
    # Additional physical queue/version state remains in original deltas.
    # The legacy collectors use the original 17 tables. Do not discard extras.
    tables={};total=0
    for t in sorted(ORIGINAL):
        m=meta[t];d=clients[m["role"]]
        rows=d.query("SELECT * FROM "+ident(t)+" LIMIT ?",[MAX_ROWS+1])
        dead=[] if t in APPEND else d.query("SELECT * FROM "+ident(tomb(t))+" LIMIT ?",[MAX_ROWS+1])
        total+=len(rows)+len(dead);require(total<=MAX_ROWS,"Trial rollback row budget exceeded")
        require(not ({tuple(key(m,r)) for r in rows}&{tuple(key(m,r)) for r in dead}),"Conflicting live and deleted key")
        seq=None if m["seq"] is None else d.query("SELECT seq FROM sqlite_sequence WHERE name=?",[t])[0]["seq"]
        if seq is not None:require(seq>=m["seq"],"Sequence regressed")
        tables[t]={"rows":rows,"deleted":dead,"seq":seq}
    return tables

def batches(items,overhead):
    part=[];n=0
    for item in items:
        cost=len(json.dumps(item,ensure_ascii=False).encode())
        require(cost<MAX_BYTES,"Single rollback statement too large")
        if part and (len(part)+overhead>=MAX_STATEMENTS or n+cost>MAX_BYTES):
            yield part;part=[];n=0
        part.append(item);n+=cost
    if part:yield part

def reconcile(clients,cfg,meta,planned,*,stop_after=None):
    for db in clients.values():local_only(db)
    closed(clients,cfg);base=clients["baseline"]
    require(verify(base,ORIGINAL)[0]["cut_id"]==cfg["cut_id"],"Wrong baseline")
    guards=guard_definitions(ORIGINAL)
    commits=0;mutations=0
    for t in sorted(ORIGINAL):
        m=meta[t];p=planned[t];items=[]
        # An append-only record can never replace distinct historical data.
        for row in p["rows"]:
            previous=get(base,t,m,key(m,row))
            if previous==row:continue
            require(t not in APPEND or previous is None,"Historical key collision")
            items.append((upsert_sql(t,m["cols"],m["pk"]),[row[c] for c in m["cols"]]))
        for row in p["deleted"]:
            require(t not in APPEND,"Historical deletion refused")
            if get(base,t,m,key(m,row)) is not None:
                items.append(("DELETE FROM "+ident(t)+" WHERE "+key_where(m),key(m,row)))
        if p["seq"] is not None:
            old=base.query("SELECT seq FROM sqlite_sequence WHERE name=?",[t])[0]["seq"]
            require(old<=p["seq"],"Baseline sequence exceeds trial")
            if old!=p["seq"]:items.append(("UPDATE sqlite_sequence SET seq=? WHERE name=?",[p["seq"],t]))
        expected=[(n,sql) for n,(table,sql) in guards.items() if table==t]
        original=[r for r in base.query("SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND tbl_name=? ORDER BY name",[t]) if not r["name"].startswith("stage29_")]
        require(sorted(r["sql"] for r in original)==sorted(m["triggers"]),"Original trigger drift")
        definitions=expected+[(r["name"],r["sql"]) for r in original]
        # Administrative change + mutation + exact guard restoration in ONE
        # transaction. No committed state has an unguarded user table.
        pre=[("DROP TRIGGER "+ident(n),[]) for n,_ in definitions]
        post=[(sql,[]) for _,sql in definitions]
        for part in batches(items,len(pre)+len(post)):
            closed(clients,cfg)
            base.batch(pre+part+post)
            verify(base,ORIGINAL)
            commits+=1;mutations+=len(part)
            if stop_after==commits:raise RuntimeError("Injected interruption after commit")
    verify_reconciled(clients,cfg,meta,planned)
    return {"batches":commits,"mutations":mutations,"source_still_sealed":True}

def verify_reconciled(clients,cfg,meta,planned):
    closed(clients,cfg);base=clients["baseline"]
    require(verify(base,ORIGINAL)[0]["cut_id"]==cfg["cut_id"],"Wrong baseline")
    for t in sorted(ORIGINAL):
        m=meta[t];p=planned[t]
        for row in p["rows"]:require(get(base,t,m,key(m,row))==row,"Rollback row differs")
        for row in p["deleted"]:require(get(base,t,m,key(m,row)) is None,"Rollback deletion differs")
        if p["seq"] is not None:require(base.query("SELECT seq FROM sqlite_sequence WHERE name=?",[t])==[{"seq":p["seq"]}],"Sequence differs")

def unseal_local(clients,cfg,meta,planned):
    # This is a rehearsal of an ADMINISTRATIVE rollback, not a routine
    # write bypass. Only after all exact readbacks and a closed idle gate.
    for db in clients.values():local_only(db)
    verify_reconciled(clients,cfg,meta,planned)
    base=clients["baseline"]
    base.batch([("DROP TRIGGER "+ident(n),[]) for n in sorted(guard_definitions(ORIGINAL))]+[("DROP TABLE "+SEAL,[])])
    require(not base.query("SELECT name FROM sqlite_schema WHERE name LIKE 'stage29_%'"),"Unexpected residual seal")
    return {"source_unsealed":True,"gate_opened":False}
