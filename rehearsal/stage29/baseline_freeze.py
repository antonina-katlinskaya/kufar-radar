"""Independent DML seal for the immutable baseline, never auto-applied.

Guards cover every allowlisted user table. D1 administrative DDL and direct
sqlite_sequence/system table writes are not prevented; credentials and
deployment routing still must be controlled. No production IDs in this test.
"""
import re
SEAL="stage29_baseline_seal"
def qi(s):
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*",s):raise ValueError("Invalid identifier")
    return '"'+s+'"'
def user_tables(db):
    return {r["name"] for r in db.query("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name<>'_cf_KV'")}
def guard_definitions(tables):
    expected={}
    for t in sorted(tables):
        for op in ("INSERT","UPDATE","DELETE"):
            n=f"stage29_frozen_{t}_{op.lower()}"
            expected[n]=(t,f"CREATE TRIGGER {qi(n)} BEFORE {op} ON {qi(t)} WHEN EXISTS(SELECT 1 FROM {SEAL} WHERE id=1) BEGIN SELECT RAISE(ABORT,'baseline is sealed'); END")
    for op in ("UPDATE","DELETE"):
        n=f"stage29_seal_no_{op.lower()}"
        expected[n]=(SEAL,f"CREATE TRIGGER {n} BEFORE {op} ON {SEAL} BEGIN SELECT RAISE(ABORT,'seal is permanent'); END")
    return expected
def names(tables):
    return set(guard_definitions(tables))
def install(db,tables,*,seal=None):
    tables=set(tables)
    if not tables or SEAL in tables or user_tables(db)!=tables:raise RuntimeError("Unexpected baseline schema")
    stmts=[("CREATE TABLE "+SEAL+"(id INTEGER PRIMARY KEY CHECK(id=1),cut_id TEXT NOT NULL,sealed_at TEXT NOT NULL)",[])]
    stmts.extend((sql,[]) for _,sql in guard_definitions(tables).values())
    if seal is not None:
        cut,stamp=seal
        if not cut or not stamp:raise ValueError("Missing cut identity")
        stmts.append(("INSERT INTO "+SEAL+" VALUES(1,?,?)",[cut,stamp]))
    if len(stmts)>100:raise RuntimeError("Guard DDL exceeds atomic batch bound")
    db.batch(stmts)
    rows=verify(db,tables)
    if seal is not None and rows!=[dict(cut_id=cut,sealed_at=stamp)]:raise RuntimeError("Seal not confirmed")
def verify(db,tables,schema=None):
    tables=set(tables)
    if schema is None:
        actual=user_tables(db)
        rows=db.query("SELECT name,tbl_name,sql FROM sqlite_schema WHERE type='trigger' AND name LIKE 'stage29_%'")
    else:
        actual={r["name"] for r in schema if r["type"]=="table" and not r["name"].startswith("sqlite_") and r["name"]!="_cf_KV"}
        rows=[r for r in schema if r["type"]=="trigger" and r["name"].startswith("stage29_")]
    if actual!=tables|{SEAL}:raise RuntimeError("Baseline schema changed")
    expected=guard_definitions(tables)
    found={r["name"]:(r["tbl_name"],r["sql"]) for r in rows}
    if found!=expected:raise RuntimeError("Incomplete or altered freeze guards")
    return db.query("SELECT cut_id,sealed_at FROM "+SEAL+" WHERE id=1")
def freeze(db,tables,cut_id,sealed_at):
    if not cut_id or not sealed_at or verify(db,tables):raise RuntimeError("Already sealed or invalid cut")
    db.execute("INSERT INTO "+SEAL+" VALUES(1,?,?)",[cut_id,sealed_at])
    assert verify(db,tables)==[{"cut_id":cut_id,"sealed_at":sealed_at}]
def reject(f):
    try:f()
    except Exception:return
    raise AssertionError("Unexpected successful mutation")
def exercise(db,other):
    db.batch([("CREATE TABLE history(id INTEGER PRIMARY KEY,value TEXT NOT NULL)",[]),("CREATE TABLE events(id INTEGER PRIMARY KEY,value TEXT NOT NULL)",[]),("INSERT INTO history VALUES(1,'old')",[]),("INSERT INTO events VALUES(1,'old')",[])])
    tables={"history","events"}
    install(db,tables)
    assert not verify(other,tables)
    other.execute("UPDATE history SET value='before' WHERE id=1")
    assert db.query("SELECT value FROM history")==[{"value":"before"}]
    # The seal and the following forbidden update are in one atomic batch.
    # A rejected batch must not publish the seal prematurely.
    reject(lambda:db.batch([("INSERT INTO "+SEAL+" VALUES(1,'bad','now')",[]),("UPDATE history SET value='bad' WHERE id=1",[])]))
    assert not verify(other,tables)
    freeze(db,tables,"synthetic-cut","2026-12-12T12:00:00Z")
    for stmt in ["INSERT INTO history VALUES(2,'new')","UPDATE history SET value='bad' WHERE id=1","DELETE FROM history WHERE id=1","INSERT OR REPLACE INTO history VALUES(1,'replace')","DELETE FROM events","UPDATE "+SEAL+" SET cut_id='bad'","DELETE FROM "+SEAL]:
        reject(lambda:other.execute(stmt))
    assert db.query("SELECT * FROM history")==[{"id":1,"value":"before"}]
    assert db.query("SELECT * FROM events")==[{"id":1,"value":"old"}]
    assert verify(other,tables)==[{"cut_id":"synthetic-cut","sealed_at":"2026-12-12T12:00:00Z"}]
    reject(lambda:freeze(other,tables,"repeat","later"))
    # A same-name trigger with the original error string but disabled condition
    # must not pass either local runtime verification or recovery verification.
    # This mutation is confined to the explicitly synthetic test database.
    name="stage29_frozen_history_update"
    _,sql=guard_definitions(tables)[name]
    db.batch([("DROP TRIGGER "+qi(name),[]),(sql.replace("WHEN EXISTS(SELECT 1 FROM "+SEAL+" WHERE id=1)","WHEN 0"),[])])
    try:
        reject(lambda:verify(other,tables))
    finally:
        db.batch([("DROP TRIGGER "+qi(name),[]),(sql,[])])
    assert verify(other,tables)==[{"cut_id":"synthetic-cut","sealed_at":"2026-12-12T12:00:00Z"}]

def main():
    import os,json,sqlite3
    from rehearsal.stage28.overlay_runtime import LocalDB
    if os.getenv("STAGE29_FREEZE_TEST")=="1":
        from rehearsal.stage28.d1_overlay_transport import D1Rest
        i="68c6123f-0497-4f92-8ee8-12a3cd5b93b5"
        def client():return D1Rest(os.environ["CF_ACCOUNT_ID"],os.environ["CF_D1_API_TOKEN"],i,readonly=False,expected_name="bir-stage29-freeze-test-20261212",allowed_ids={i})
        a,b=client(),client()
        assert not user_tables(a)
        exercise(a,b)
        print("STAGE29_D1_FREEZE "+json.dumps({"read_after_seal":True,"insert_update_delete_rejected":True,"replace_rejected":True,"seal_rollback_verified":True,"seal_cannot_be_removed_by_dml":True,"separate_clients":True,"production_writes":0,"d1_metrics":dict(a.metrics+b.metrics)},sort_keys=True))
    else:
        db=LocalDB(sqlite3.connect(":memory:"));exercise(db,db)
        print("STAGE29_FREEZE_LOCAL passed")
if __name__=="__main__":main()
