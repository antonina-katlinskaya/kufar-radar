"""Non-locking coordinated capture of four changing D1 databases.

Uses only SELECT, primary-key pagination, exact sequence/DDL restoration.
The complete snapshot is rejected if ANY role revision changes during capture
or if active/uncertain owners are observed. Does not stop scheduled collection.
A caller supplies a conservative read allowance, with account reserve checked
before connecting to a future production runtime.
"""
import contextlib,json,re,sqlite3,tempfile,os
from pathlib import Path
from rehearsal.stage28.overlay_runtime import ROLES
from rehearsal.stage27.verify import database_fingerprint,q
from rehearsal.stage29.runtime_entry import SCHEMA_SQL
import pysqlite3 as sqlite
# Control/ledger transitions must increment the shared revision as well.
# Otherwise a completed job that made no data mutations could race capture.
CONTROL_REVISION_DDL=[
 (f"CREATE TRIGGER stage29_capture_rev_{table}_{op.lower()} AFTER {op} ON {table} BEGIN UPDATE overlay_revision SET expected=rev,rev=rev+1 WHERE id=1; END",[])
 for table in ("cutover_control","cutover_owners","stage29_tick_runs")
 for op in ("INSERT","UPDATE","DELETE")
]
def install_capture_guards(db):
    db.batch(CONTROL_REVISION_DDL)
def verify_capture_guards(db):
    expected={sql.split()[2]:sql for sql,_ in CONTROL_REVISION_DDL}
    actual={r["name"]:r["sql"] for r in db.query("SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND name LIKE 'stage29_capture_rev_%'")}
    if actual!=expected:raise CaptureBusy("Missing or altered capture revision guards")
class CaptureBusy(RuntimeError):pass
class CaptureBudget(RuntimeError):pass
class Budget:
    def __init__(self,clients,limit):
        if not isinstance(limit,int) or not 1<=limit<=500000:raise ValueError("Invalid bounded backup read allowance")
        self.clients=clients;self.limit=limit;self.initial=self.used()
    def used(self):
        return sum(c.metrics.get("rows_read",0) if hasattr(c,"metrics") else c.reads for c in self.clients.values())
    def check(self,next_rows=0):
        if self.used()-self.initial+next_rows>self.limit:raise CaptureBudget("Backup read allowance exhausted")
    def query(self,db,sql,params=(),anticipated=100):
        self.check(anticipated)
        rows=db.query(sql,list(params))
        self.check()
        return rows
def marker(rt,budget):
    # Check before and after each round. No new writer is admitted by backup.
    state,owners=rt.gate.state()
    if state!={"mode":"overlay","epoch":rt.cfg["epoch"],"closed":0} or owners:raise CaptureBusy("Collector active or gate closed")
    revs={r:budget.query(rt.clients[r],"SELECT rev FROM overlay_revision WHERE id=1",anticipated=2)[0]["rev"] for r in ROLES}
    state2,owners2=rt.gate.state()
    if state2!=state or owners2:raise CaptureBusy("Concurrent collector")
    budget.check()
    return revs
def table_columns(c,t):
    rows=list(c.execute("PRAGMA table_info("+q(t)+")"))
    cols=[r[1] for r in rows];pk=[r[1] for r in sorted((x for x in rows if x[5]),key=lambda x:x[5])]
    if not pk or any("BLOB" in str(r[2]).upper() for r in rows):raise ValueError("Unverified capture schema")
    return cols,pk
def dump_db(db,target,budget):
    schema=budget.query(db,SCHEMA_SQL,anticipated=300)
    # No Cloudflare _cf_KV or sqlite internal data in the application backup.
    tables=[r for r in schema if r["type"]=="table"]
    if len(tables)>64:raise ValueError("Unexpected capture schema")
    count=0
    with contextlib.closing(sqlite.connect(str(target))) as c:
        for row in tables:c.execute(row["sql"])
        for row in tables:
            t=row["name"];cols,pk=table_columns(c,t);cursor=None
            order=",".join(q(x) for x in pk)
            # Even sixteen maximum-size D1 rows fit under the 50MB result cap.
            size=16 if t in ("kufar_ads_live","bir_objects","bir_events","kufar_bridge_events","pending_proposals","service_state","kufar_profile_cycle_seen","kufar_bridge_seen_state") else 75
            while True:
                sql="SELECT * FROM "+q(t)
                if cursor is not None:
                    sql+=(" WHERE "+order+">?" if len(pk)==1 else " WHERE ("+order+")>("+",".join("?" for _ in pk)+")")
                sql+=" ORDER BY "+order+" LIMIT "+str(size)
                part=budget.query(db,sql,cursor or [],anticipated=size*3+10)
                if not part:break
                if any(set(r)!=set(cols) for r in part):raise ValueError("Unexpected captured columns")
                for row in part:
                    for v in row.values():
                        if isinstance(v,(dict,list,bytes)) or isinstance(v,int) and abs(v)>2**53-1:raise ValueError("Unsupported exact D1 value")
                c.executemany("INSERT INTO "+q(t)+"("+",".join(map(q,cols))+") VALUES("+",".join("?" for _ in cols)+")",[[r[k] for k in cols] for r in part])
                count+=len(part);next_cursor=[part[-1][k] for k in pk]
                if next_cursor==cursor:raise ValueError("Capture cursor did not advance")
                cursor=next_cursor
                if len(part)<size:break
        if c.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
            seq=budget.query(db,"SELECT name,seq FROM sqlite_sequence ORDER BY name",anticipated=32)
            c.execute("DELETE FROM sqlite_sequence")
            c.executemany("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",[(r["name"],r["seq"]) for r in seq])
        for kind in ("index","view","trigger"):
            for row in schema:
                if row["type"]==kind:c.execute(row["sql"])
        c.commit()
        fp=database_fingerprint(c)
        assert fp["rows"]==count
    return fp
def capture(rt,destination,read_allowance):
    dest=Path(destination)
    if dest.exists():raise FileExistsError("Refuse to replace captured set")
    budget=Budget(rt.clients,read_allowance)
    verify_capture_guards(rt.clients["shared"])
    before=marker(rt,budget)
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="capture-stage-",dir=dest.parent) as tmp:
        out=Path(tmp)/"verified";out.mkdir();reports={}
        for role in ROLES:
            reports[role]=dump_db(rt.clients[role],out/(role+".sqlite"),budget)
        after=marker(rt,budget)
        if before!=after:raise CaptureBusy("Revision advanced while capturing")
        for role in ROLES:
            with contextlib.closing(sqlite.connect(str(out/(role+".sqlite")))) as c:
                if c.execute("SELECT rev FROM overlay_revision WHERE id=1").fetchone()[0]!=before[role]:raise CaptureBusy("Captured revision differs")
                if role=="shared":
                    if c.execute("SELECT mode,epoch,closed FROM cutover_control WHERE id=1").fetchall()!=[("overlay",rt.cfg["epoch"],0)] or c.execute("SELECT COUNT(*) FROM cutover_owners").fetchone()[0] or c.execute("SELECT COUNT(*) FROM stage29_tick_runs WHERE state='running'").fetchone()[0]:raise CaptureBusy("Captured gate not idle")
        budget.check()
        out.rename(dest)
    return {"revisions":before,"rows":sum(x["rows"] for x in reports.values()),"read_usage":budget.used()-budget.initial,"reports":reports}
