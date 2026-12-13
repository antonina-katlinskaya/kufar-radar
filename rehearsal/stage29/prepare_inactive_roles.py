"""Prepare four permanent-but-INACTIVE delta roles. No production table DML.

Only the four specifically created destinations are writable. No source
record is copied. The source schema may continue changing until cutover;
the final cut must re-verify the schema and set all actual sequence values.
The gate stays closed and overlay_identity has NO row: activation is not
possible using the normal runtimes. This script cannot seal the baseline,
assign an active cut identity, change a Worker or switch the gate.
"""
import contextlib,copy,json,os,sqlite3
from rehearsal.stage28.overlay_runtime import LocalDB,initialize,ROLES,ident
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage29.runtime_entry import schema_metadata,ORIGINAL,SCOPED_GATE_DDL
from rehearsal.stage29.d1_cutover_gate import DDL as GATE_DDL,RemoteGate
from rehearsal.stage29.tick_ledger import DDL as TICK_DDL
from rehearsal.stage29.capture_delta import CONTROL_REVISION_DDL
BINDINGS={
 "baseline":{"id":"d8dd0219-8070-4f48-980d-312eba26209e","name":"bir-minsk-world-history"},
 "bir":{"id":"71c386de-efd6-4d8b-a1c0-08aedd275075","name":"bir-overlay-bir"},
 "ads":{"id":"1e77ace2-bb10-4c7c-bd6d-8f6445a696c3","name":"bir-overlay-ads"},
 "bridge":{"id":"47808f63-27b8-408a-87c0-fbd1fbdb9174","name":"bir-overlay-bridge"},
 "shared":{"id":"80e578af-9715-4d4a-9bad-b5495338b480","name":"bir-overlay-shared"}
}
SCHEMA="SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name<>'_cf_KV' AND tbl_name<>'_cf_KV' ORDER BY type,name"
IDENTITY="CREATE TABLE overlay_identity(id INTEGER PRIMARY KEY CHECK(id=1),role TEXT NOT NULL,cut_id TEXT NOT NULL,schema_digest TEXT NOT NULL)"
class Recorder(LocalDB):
    def __init__(self,c):super().__init__(c);self.statements=[]
    def batch(self,stmts):
        self.statements.extend(stmts)
        return super().batch(stmts)
def plan(meta,role):
    # The current sequence is NOT final. Seed at zero now, only on empty
    # targets. The final coordinated cut must replace it with sealed values.
    m=copy.deepcopy(meta)
    for entry in m.values():
        if entry["seq"] is not None:entry["seq"]=0
    with contextlib.closing(sqlite3.connect(":memory:")) as c:
        db=Recorder(c)
        initialize(db,m,role)
        db.batch([(s,[]) for t,v in m.items() if v["role"]==role for s in v["triggers"]])
        db.execute(IDENTITY)
        if role=="shared":
            db.batch([(s,[]) for s in GATE_DDL])
            db.execute(SCOPED_GATE_DDL)
            db.execute(TICK_DDL)
            db.execute("UPDATE cutover_control SET closed=1,expected=0 WHERE id=1")
            db.batch(CONTROL_REVISION_DDL)
        if len(db.statements)>100:raise RuntimeError("Single-role setup exceeds atomic REST statement bound")
        return db.statements,db.query(SCHEMA)
def verify(db,expected,role,meta):
    actual=db.query(SCHEMA)
    if actual!=expected:raise RuntimeError("Staging schema differs: "+role)
    operational=[t for t,m in meta.items() if m["role"]==role]
    tables={x["name"] for x in expected if x["type"]=="table"}
    for t in sorted(tables-{"overlay_revision","cutover_control"}):
        if db.query("SELECT COUNT(*) AS n FROM "+ident(t))!=[{"n":0}]:raise RuntimeError("Unexpected rows in inactive role "+t)
    if db.query("SELECT rev,expected FROM overlay_revision WHERE id=1")!=[{"rev":0,"expected":0}]:raise RuntimeError("Staging revision differs")
    seq=[t for t in operational if meta[t]["seq"] is not None]
    if seq:
        expected_seq=[{"name":t,"seq":0} for t in sorted(seq)]
        if db.query("SELECT name,seq FROM sqlite_sequence ORDER BY name")!=expected_seq:raise RuntimeError("Unexpected provisional sequence")
    if role=="shared" and RemoteGate(db).state()!=({"mode":"legacy","epoch":0,"closed":1},[]):raise RuntimeError("Staging gate not closed")
    return {"operational_tables":len(operational),"schema_objects":len(expected),"original_triggers":sum(len(meta[t]["triggers"]) for t in operational),"listing_and_history_rows":0,"identity_rows":0,"provisional_sequences":len(seq)}
def prepare(clients):
    if set(clients)!={"baseline",*ROLES}:raise ValueError("Wrong bindings")
    base=clients["baseline"]
    meta,_=schema_metadata(base)
    if {t for t,m in meta.items() if m["base"]}!=ORIGINAL:raise RuntimeError("Unexpected baseline schema")
    plans={role:plan(meta,role) for role in ROLES}
    # Validate all destinations before touching any. An existing complete
    # identical inactive role can be verified; anything else refuses.
    pending=[]
    for role,(stmts,expected) in plans.items():
        current=clients[role].query(SCHEMA)
        if not current:pending.append(role)
        else:verify(clients[role],expected,role,meta)
    result={}
    for role,(stmts,expected) in plans.items():
        d=clients[role]
        if role in pending:
            if d.query(SCHEMA):raise RuntimeError("Staging destination changed")
            d.batch(stmts)
        result[role]=verify(d,expected,role,meta)
        result[role]["created_schema"]=role in pending
    return {"roles":result,"all_inactive":True,"source_rows_copied":0,"baseline_writes":getattr(base,"metrics",{}).get("rows_written",0),"final_cut_identity_assigned":False,"final_sequences_assigned":False,"schedules_changed":False}
def main():
    if os.getenv("STAGE29_PREPARE_INACTIVE")!="1":raise SystemExit("Explicit staging opt-in required")
    account=os.environ["CF_ACCOUNT_ID"];token=os.environ["CF_D1_API_TOKEN"]
    allowed={v["id"] for v in BINDINGS.values()}
    clients={role:D1Rest(account,token,v["id"],readonly=role=="baseline",expected_name=v["name"],allowed_ids=allowed) for role,v in BINDINGS.items()}
    result=prepare(clients)
    assert result["baseline_writes"]==0
    result["metrics"]={r:dict(d.metrics) for r,d in clients.items()}
    print("STAGE29_INACTIVE_ROLES "+json.dumps(result,sort_keys=True),flush=True)
if __name__=="__main__":main()
