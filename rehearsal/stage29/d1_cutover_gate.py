"""D1-compatible cutover coordinator.

All producers must use this coordinator before the actual cutover. It does
not auto-expire a crashed owner: an unconfirmed remote operation may still
commit. The gate is not proof that existing independent writers are routed.
"""
DDL=[
 "CREATE TABLE cutover_control(id INTEGER PRIMARY KEY CHECK(id=1),mode TEXT NOT NULL CHECK(mode IN ('legacy','overlay')),epoch INTEGER NOT NULL,closed INTEGER NOT NULL CHECK(closed IN (0,1)),expected INTEGER NOT NULL)",
 "INSERT INTO cutover_control VALUES(1,'legacy',0,0,0)",
 "CREATE TABLE cutover_owners(run_id TEXT PRIMARY KEY,epoch INTEGER NOT NULL,mode TEXT NOT NULL)",
 """CREATE TRIGGER cutover_admission BEFORE INSERT ON cutover_owners
 WHEN NOT EXISTS(SELECT 1 FROM cutover_control WHERE id=1 AND closed=0 AND epoch=NEW.epoch AND mode=NEW.mode)
 BEGIN SELECT RAISE(ABORT,'cutover admission refused'); END""",
 """CREATE TRIGGER cutover_transition BEFORE UPDATE ON cutover_control
 WHEN NEW.expected<>OLD.epoch OR NOT (
 (NEW.epoch=OLD.epoch AND NEW.mode=OLD.mode AND NEW.closed=1) OR
 (NEW.epoch=OLD.epoch+1 AND OLD.closed=1 AND NEW.closed=0 AND NOT EXISTS(SELECT 1 FROM cutover_owners))
 )
 BEGIN SELECT RAISE(ABORT,'cutover transition refused'); END"""
]
class RemoteGate:
    def __init__(self,db):self.db=db
    def initialize(self):
        names=self.db.query("SELECT name FROM sqlite_schema WHERE name IN ('cutover_control','cutover_owners','cutover_admission','cutover_transition')")
        if names:raise RuntimeError("Coordinator already initialized or incomplete")
        self.db.batch([(s,[]) for s in DDL])
    def state(self):
        rows=self.db.query("SELECT mode,epoch,closed FROM cutover_control WHERE id=1")
        if len(rows)!=1:raise RuntimeError("Invalid gate state")
        owners=self.db.query("SELECT run_id,mode,epoch FROM cutover_owners ORDER BY run_id")
        return rows[0],owners
    def enter(self,run_id,mode,epoch):
        if not run_id or len(run_id)>200 or mode not in ("legacy","overlay"):raise ValueError("Invalid owner")
        self.db.execute("INSERT INTO cutover_owners(run_id,epoch,mode) VALUES(?,?,?)",[run_id,epoch,mode])
    def leave(self,run_id,mode,epoch):
        # A caller may release only its own unique run identifier, after all
        # operations have settled. Never release a timed-out foreign owner.
        self.db.execute("DELETE FROM cutover_owners WHERE run_id=? AND epoch=? AND mode=?",[run_id,epoch,mode])
    def close(self,epoch):
        self.db.execute("UPDATE cutover_control SET closed=1,expected=? WHERE id=1",[epoch])
    def switch(self,epoch,mode,*,roles_verified,backup_verified,quota_verified,all_writers_routed):
        if mode not in ("legacy","overlay"):raise ValueError("Invalid mode")
        if not (roles_verified and backup_verified and quota_verified and all_writers_routed):raise RuntimeError("Readiness gate failed")
        self.db.execute("UPDATE cutover_control SET mode=?,epoch=?,closed=0,expected=? WHERE id=1",[mode,epoch+1,epoch])
def reject(fn):
    try:fn()
    except Exception:return
    raise AssertionError("Unsafe transition accepted")
def exercise(db,second):
    g=RemoteGate(db);g.initialize();h=RemoteGate(second)
    flags=dict(roles_verified=True,backup_verified=True,quota_verified=True,all_writers_routed=True)
    g.enter("legacy-active","legacy",0)
    h.close(0)
    reject(lambda:g.enter("late","legacy",0))
    reject(lambda:g.switch(0,"overlay",**flags))
    assert h.state()==({"mode":"legacy","epoch":0,"closed":1},[{"run_id":"legacy-active","mode":"legacy","epoch":0}])
    # Incorrect epoch must not release another epoch's owner.
    h.leave("legacy-active","legacy",1)
    assert len(g.state()[1])==1
    g.leave("legacy-active","legacy",0)
    reject(lambda:h.switch(0,"overlay",**{**flags,"quota_verified":False}))
    reject(lambda:h.switch(0,"overlay",**{**flags,"all_writers_routed":False}))
    h.switch(0,"overlay",**flags)
    reject(lambda:g.enter("stale","legacy",0))
    reject(lambda:g.close(0))
    assert g.state()==({"mode":"overlay","epoch":1,"closed":0},[])
    g.enter("overlay-active","overlay",1)
    h.close(1)
    reject(lambda:h.switch(1,"legacy",**flags))
    g.leave("overlay-active","overlay",1)
    h.switch(1,"legacy",**flags)
    reject(lambda:g.enter("obsolete-overlay","overlay",1))
    assert g.state()==({"mode":"legacy","epoch":2,"closed":0},[])
def main():
    import json,os,sqlite3
    from rehearsal.stage28.overlay_runtime import LocalDB
    if os.getenv("STAGE29_D1_FENCE_TEST")=="1":
        from rehearsal.stage28.d1_overlay_transport import D1Rest
        db_id="53757c8c-22d3-45ea-bd68-fa5a2aeade3c"
        kw=dict(readonly=False,expected_name="bir-stage29-fence-test-20261212",allowed_ids={db_id})
        def client():return D1Rest(os.environ["CF_ACCOUNT_ID"],os.environ["CF_D1_API_TOKEN"],db_id,**kw)
        a,b=client(),client()
        assert not a.query("SELECT name FROM sqlite_schema WHERE type='table' AND name<>'_cf_KV'")
        exercise(a,b)
        metrics=dict(a.metrics+b.metrics)
        print("STAGE29_D1_FENCE "+json.dumps({"durable":True,"separate_clients":True,"active_owner_blocks":True,"stale_epoch_blocks":True,"quota_gate_blocks":True,"reverse_transition":True,"actual_production_writers_routed":False,"production_writes":0,"d1_metrics":metrics},sort_keys=True))
    else:
        db=LocalDB(sqlite3.connect(":memory:"));exercise(db,db)
        print("STAGE29_REMOTE_FENCE_LOCAL passed")
if __name__=="__main__":main()
