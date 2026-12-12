def main():
    import contextlib,json,sys,tempfile,os
    from pathlib import Path
    from rehearsal.stage29.capture_delta import capture,CaptureBusy,CaptureBudget
    from rehearsal.stage29.runtime_entry import Runtime
    from rehearsal.stage28.overlay_runtime import LocalDB,ROLES
    from rehearsal.stage29.sparse_checkpoint import open_db
    from rehearsal.stage27.verify import database_fingerprint
    assert not os.getenv("CF_D1_API_TOKEN")
    root=Path(sys.argv[1]);cfg=json.loads((root/"config.json").read_text())
    clients={"baseline":LocalDB(open_db(root/"baseline.sqlite"))}
    clients.update({r:LocalDB(open_db(root/(r+".sqlite"))) for r in ROLES})
    try:
        rt=Runtime(cfg,clients)
        with tempfile.TemporaryDirectory() as tmp:
            t=Path(tmp);report=capture(rt,t/"capture",100000)
            for role in ROLES:
                with contextlib.closing(open_db(t/"capture"/(role+".sqlite"))) as copy:
                    assert database_fingerprint(copy)==database_fingerprint(clients[role].c),role
            try:capture(rt,t/"low",100)
            except CaptureBudget:pass
            else:raise AssertionError("Low allowance ignored")
            assert not (t/"low").exists()
            # Simulate another writer advancing a role between capture and
            # final validation. Do not actually change the sealed source.
            bir=clients["bir"];original=bir.query;revs=0
            def race(s,p=None):
                nonlocal revs
                result=original(s,p)
                if s=="SELECT rev FROM overlay_revision WHERE id=1":
                    revs+=1
                    if revs>=2:result=[{"rev":result[0]["rev"]+1}]
                return result
            bir.query=race
            try:capture(rt,t/"race",100000)
            except CaptureBusy:pass
            else:raise AssertionError("Concurrent revision accepted")
            assert not (t/"race").exists()
            print("STAGE29_NONLOCKING_CAPTURE "+json.dumps({"rows":report["rows"],"exact_four_physical_fingerprints":True,"read_proxy":report["read_usage"],"budget_gate":True,"revision_change_rejected":True,"partial_capture_not_published":True,"production_writes":0}),flush=True)
    finally:
        for c in clients.values():c.c.close()
if __name__=="__main__":main()
