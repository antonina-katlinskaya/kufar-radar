def main():
    import sqlite3,os,io,json
    from rehearsal.stage28.overlay_runtime import LocalDB
    from rehearsal.stage29.runtime_entry import SCOPED_GATE_DDL
    from rehearsal.stage29.d1_cutover_gate import RemoteGate
    from rehearsal.stage29.tick_ledger import DDL
    from rehearsal.stage29.remote_rpc import serve
    db=LocalDB(sqlite3.connect(":memory:"));gate=RemoteGate(db);gate.initialize();db.execute(SCOPED_GATE_DDL);db.execute(DDL)
    gate.close(0);gate.switch(0,"overlay",roles_verified=True,backup_verified=True,quota_verified=True,all_writers_routed=True)
    class Runtime:
        cfg={"epoch":1};clients={"shared":db}
        def __init__(self):self.owner=None;self.gate=gate
        def acquire(self,id):gate.enter(id,"overlay",1);self.owner=id
        def release(self):gate.leave(self.owner,"overlay",1);self.owner=None
        def metrics(self):return {}
    def call(slot,ops):
        os.environ["STAGE29_SCHEDULED_SLOT"]=slot
        rt=Runtime();out=io.StringIO()
        complete=serve(rt,[json.dumps({"op":op}) for op in ops],out,"bir")
        return complete,[json.loads(l) for l in out.getvalue().splitlines()],rt
    slot="2026-12-12T12:00:00Z"
    ok,rows,rt=call(slot,["admission","finish"]);assert ok and rows[0]["result"]["admitted"] and rt.owner is None
    ok,rows,rt=call(slot,["admission","metrics"]);assert ok and rows[0]["result"]["duplicate_tick"] and rt.owner is None
    slot="2026-12-12T12:15:00Z"
    ok,rows,rt=call(slot,["admission","abort"]);assert ok and not rows[1]["result"]["success"]
    ok,rows,rt=call(slot,["admission","finish"]);assert ok and rows[0]["result"]["admitted"]
    slot="2026-12-12T12:30:00Z"
    db.uncertain_write=True
    ok,rows,rt=call(slot,["admission","finish"]);assert not ok and not rows[1]["ok"] and rt.owner
    assert gate.state()[1] and db.query("SELECT state FROM stage29_tick_runs WHERE slot=?",["2026-12-12T12:30:00+00:00"])==[{"state":"running"}]
    os.environ.pop("STAGE29_SCHEDULED_SLOT",None)
    print("STAGE29_TICK_LEDGER "+json.dumps({"completed_duplicate_skipped":True,"clean_failure_retry":True,"uncertain_owner_retained":True,"atomic_completion":True,"production_writes":0}))
if __name__=="__main__":main()
