"""Verify final binding on the actual source schema and sequence values only."""
def main():
    import contextlib,json,os,sqlite3,sys,uuid
    from rehearsal.stage28.cutover_rehearsal import dbopen
    from rehearsal.stage28.overlay_runtime import LocalDB,ROLES
    from rehearsal.stage29.prepare_inactive_roles import prepare
    from rehearsal.stage29.finalize_inactive_roles import finalize
    from rehearsal.stage29.runtime_entry import ORIGINAL,Runtime
    from rehearsal.stage29.baseline_freeze import install,freeze
    from rehearsal.stage29.d1_cutover_gate import RemoteGate
    assert not os.getenv("CF_ACCOUNT_ID") and not os.getenv("CF_D1_API_TOKEN")
    def rejects(fn):
        try:fn()
        except RuntimeError:return
        raise AssertionError("Unsafe operation accepted")
    with contextlib.ExitStack() as stack:
        source=stack.enter_context(contextlib.closing(dbopen(sys.argv[1],True)))
        dbs={r:LocalDB(stack.enter_context(contextlib.closing(sqlite3.connect(":memory:")))) for r in ("baseline",*ROLES)}
        base=dbs["baseline"]
        for kind in ("table","index","trigger"):
            base.batch([(row[0],[]) for row in source.execute("SELECT sql FROM sqlite_schema WHERE type=? AND tbl_name NOT LIKE 'sqlite_%' AND sql IS NOT NULL AND type<>'view' ORDER BY name",(kind,))])
        seq=list(source.execute("SELECT name,seq FROM sqlite_sequence ORDER BY name"))
        assert seq and all(t in ORIGINAL for t,v in seq)
        base.batch([("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",list(row)) for row in seq])
        bindings={r:{"id":str(uuid.uuid4()),"name":"bir-overlay-fixture-"+r} for r in dbs}
        prep=prepare(dbs);assert prep["all_inactive"]
        assert not any(v["created_schema"] for v in prepare(dbs)["roles"].values())
        rejects(lambda:finalize(dbs,bindings,"stage29-final-fixture",apply=True))
        install(base,ORIGINAL);freeze(base,ORIGINAL,"stage29-final-fixture","2026-12-12T12:00:00Z")
        writes=base.writes
        draft=finalize(dbs,bindings,"stage29-final-fixture")
        assert len(draft["planned_new_roles"])==4 and not draft["activated"]
        # Simulate one destination failing before its transaction commits.
        d=dbs["ads"];batch=d.batch
        def fail(_):raise RuntimeError("Injected destination interruption")
        d.batch=fail
        rejects(lambda:finalize(dbs,bindings,"stage29-final-fixture",apply=True))
        d.batch=batch
        partial=finalize(dbs,bindings,"stage29-final-fixture")
        assert partial["planned_new_roles"]==["ads","bridge","shared"]
        result=finalize(dbs,bindings,"stage29-final-fixture",apply=True)
        assert len(result["ready_roles"])==4
        rt=Runtime(result["config"],dbs)
        rejects(lambda:rt.acquire("radar:fixture"))
        assert rt.gate.state()==({"mode":"legacy","epoch":0,"closed":1},[])
        writes_after={r:d.writes for r,d in dbs.items()}
        again=finalize(dbs,bindings,"stage29-final-fixture",apply=True)
        assert again["planned_new_roles"]==[] and writes_after=={r:d.writes for r,d in dbs.items()}
        assert base.writes==writes
        assert sum(len(dbs[r].query("SELECT role FROM overlay_identity")) for r in ROLES)==4
        print("STAGE29_FINAL_BINDING "+json.dumps({"roles":4,"real_sequence_values":len(seq),"partial_failure_recovered":True,"repeat_writes":0,"unsealed_rejected":True,"activation_blocked":True,"source_writes_after_seal":0,"production_writes":0}),flush=True)
if __name__=="__main__":main()
