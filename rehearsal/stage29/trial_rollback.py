"""Bounded trial rollback, rehearsal only. Preserve the sealed source until
all delta records and sequences are reconciled. Default access is local only; an explicit external coordinator must authorize any remote client.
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
MAX_PLAN_BYTES=16_000_000
READ_PAGE=16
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
def get_many(db,t,m,keys):
    # Keep both bound parameters and maximum response size small. No global
    # table scan; SQLite can seek each exact primary key independently.
    out={}
    step=min(READ_PAGE,max(1,90//len(m["pk"])))
    for i in range(0,len(keys),step):
        part=keys[i:i+step]
        sql="SELECT * FROM "+ident(t)+" WHERE "+" OR ".join("("+key_where(m)+")" for _ in part)
        for row in db.query(sql,[v for k in part for v in k]):
            k=tuple(key(m,row))
            require(k not in out,"Duplicate primary key")
            out[k]=row
    return out

def page_rows(db,t,m,limit):
    # The legacy tables may contain large raw payloads. A LIMIT 10001 read
    # is not safe for D1 response limits; page by exact primary key.
    cursor=None;out=[];cols=",".join(map(ident,m["pk"]))
    while True:
        n=min(READ_PAGE,limit+1-len(out))
        require(n>0,"Trial rollback row budget exceeded")
        sql="SELECT * FROM "+ident(t)
        if cursor is not None:
            sql+=" WHERE "+(cols+">?" if len(m["pk"])==1 else "("+cols+")>("+",".join("?" for _ in m["pk"])+")")
        rows=db.query(sql+" ORDER BY "+cols+" LIMIT ?",([*cursor] if cursor is not None else [])+[n])
        out.extend(rows)
        require(len(out)<=limit,"Trial rollback row budget exceeded")
        if len(rows)<n:break
        new=key(m,rows[-1]);require(new!=cursor,"Pagination stalled")
        cursor=new
    return out

def closed(clients,cfg):
    require(RemoteGate(clients["shared"]).state()==({"mode":"overlay","epoch":cfg["epoch"],"closed":1},[]),"Overlay must be closed with no owners")
    require(clients["shared"].query("SELECT run_id FROM stage29_tick_runs WHERE state='running' LIMIT 1")==[],"Unresolved tick")
    require(clients["ads"].query("SELECT ad_id FROM pending_proposals LIMIT 1")==[],"Unresolved proposal queue")
    for r in ROLES:
        require(clients[r].query("SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1")==[{"role":r,"cut_id":cfg["cut_id"],"schema_digest":cfg["schema_digest"]}],"Delta identity differs")

def plan(clients,cfg,meta,*,access=local_only,max_rows=MAX_ROWS,max_bytes=MAX_PLAN_BYTES):
    require(1<=max_rows<=MAX_ROWS and 1<=max_bytes<=MAX_PLAN_BYTES,"Invalid rollback budget")
    for db in clients.values():access(db)
    closed(clients,cfg)
    base=clients["baseline"]
    require(verify(base,ORIGINAL)[0]["cut_id"]==cfg["cut_id"],"Wrong baseline")
    from . import grouped_return as gr
    if gr.active(cfg):
        return grouped_plan(clients,meta,max_rows,max_bytes,cfg=cfg)
    return _delta_plan(clients,meta,max_rows,max_bytes)

def grouped_plan(clients,meta,max_rows,max_bytes,*,cfg=None):
    from . import grouped_return as gr
    parts={}
    for group in gr.groups(ORIGINAL):
        parts.update(_delta_plan(clients,meta,min(max_rows,gr.cap.MAX_TRIAL_ROWS),max_bytes,names=group))
    require(sum(len(json.dumps(v,ensure_ascii=False).encode()) for v in parts.values())<=max_bytes,"Aggregate rollback bytes exceeded")
    gr.verify_parts(parts,meta,cfg)
    return parts

def _delta_plan(clients,meta,max_rows,max_bytes,*,names=ORIGINAL):
    # Additional physical queue/version state remains in original deltas.
    # The legacy collectors use the original 17 tables. Do not discard extras.
    tables={};total=0;total_bytes=0
    for t in sorted(names):
        m=meta[t];d=clients[m["role"]]
        rows=page_rows(d,t,m,max_rows-total)
        total+=len(rows)
        dead=[] if t in APPEND else page_rows(d,tomb(t),m,max_rows-total)
        total+=len(dead);require(total<=max_rows,"Trial rollback row budget exceeded")
        require(not ({tuple(key(m,r)) for r in rows}&{tuple(key(m,r)) for r in dead}),"Conflicting live and deleted key")
        seq=None if m["seq"] is None else d.query("SELECT seq FROM sqlite_sequence WHERE name=?",[t])[0]["seq"]
        if seq is not None:require(seq>=m["seq"],"Sequence regressed")
        tables[t]={"rows":rows,"deleted":dead,"seq":seq}
        total_bytes+=len(json.dumps(tables[t],ensure_ascii=False).encode())
        require(total_bytes<=max_bytes,"Trial rollback byte budget exceeded")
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

def reconcile(clients,cfg,meta,planned,*,stop_after=None,access=local_only,before_batch=None):
    for db in clients.values():access(db)
    closed(clients,cfg);base=clients["baseline"]
    require(verify(base,ORIGINAL)[0]["cut_id"]==cfg["cut_id"],"Wrong baseline")
    guards=guard_definitions(ORIGINAL)
    commits=0;mutations=0
    from . import grouped_return as gr
    order=sorted(ORIGINAL)
    if gr.active(cfg):
        first,second=gr.groups(ORIGINAL)
        order=sorted(first)+sorted(second)
    for t in order:
        if gr.active(cfg) and t==min(second):
            _verify_rows(clients,meta,planned,names=first)
        m=meta[t];p=planned[t];items=[]
        current=get_many(base,t,m,[key(m,r) for r in p["rows"]+p["deleted"]])
        # An append-only record can never replace distinct historical data.
        for row in p["rows"]:
            previous=current.get(tuple(key(m,row)))
            if previous==row:continue
            require(t not in APPEND or previous is None,"Historical key collision")
            items.append((upsert_sql(t,m["cols"],m["pk"]),[row[c] for c in m["cols"]]))
        for row in p["deleted"]:
            require(t not in APPEND,"Historical deletion refused")
            if tuple(key(m,row)) in current:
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
            if before_batch is not None:before_batch(pre+part+post)
            base.batch(pre+part+post)
            verify(base,ORIGINAL)
            commits+=1;mutations+=len(part)
            if stop_after==commits:raise RuntimeError("Injected interruption after commit")
    verify_reconciled(clients,cfg,meta,planned)
    return {"batches":commits,"mutations":mutations,"source_still_sealed":True}

def verify_reconciled(clients,cfg,meta,planned):
    closed(clients,cfg);base=clients["baseline"]
    require(verify(base,ORIGINAL)[0]["cut_id"]==cfg["cut_id"],"Wrong baseline")
    _verify_rows(clients,meta,planned)

def _verify_rows(clients,meta,planned,*,names=ORIGINAL):
    base=clients["baseline"]
    for t in sorted(names):
        m=meta[t];p=planned[t]
        current=get_many(base,t,m,[key(m,r) for r in p["rows"]+p["deleted"]])
        for row in p["rows"]:require(current.get(tuple(key(m,row)))==row,"Rollback row differs")
        for row in p["deleted"]:require(tuple(key(m,row)) not in current,"Rollback deletion differs")
        if p["seq"] is not None:require(base.query("SELECT seq FROM sqlite_sequence WHERE name=?",[t])==[{"seq":p["seq"]}],"Sequence differs")

def unseal_local(clients,cfg,meta,planned,*,access=local_only,before_batch=None):
    # This is a rehearsal of an ADMINISTRATIVE rollback, not a routine
    # write bypass. Only after all exact readbacks and a closed idle gate.
    for db in clients.values():access(db)
    verify_reconciled(clients,cfg,meta,planned)
    base=clients["baseline"]
    stmts=[("DROP TRIGGER "+ident(n),[]) for n in sorted(guard_definitions(ORIGINAL))]+[("DROP TABLE "+SEAL,[])]
    if before_batch is not None:before_batch(stmts)
    base.batch(stmts)
    require(not base.query("SELECT name FROM sqlite_schema WHERE name LIKE 'stage29_%'"),"Unexpected residual seal")
    return {"source_unsealed":True,"gate_opened":False}
