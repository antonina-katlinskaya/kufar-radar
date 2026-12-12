"""Isolated test fixture: real backup copies, local transport only."""
def main():
    import contextlib,sys,json,os,uuid
    from pathlib import Path
    from rehearsal.stage28.overlay_runtime import LocalDB,Overlay,initialize,ROLES
    from rehearsal.stage28.cutover_rehearsal import dbopen
    from rehearsal.stage29.quota_replay import seed
    from rehearsal.stage29.baseline_freeze import install,freeze
    from rehearsal.stage29.d1_cutover_gate import RemoteGate
    from rehearsal.stage29.runtime_entry import Runtime,ORIGINAL,schema_metadata,SCOPED_GATE_DDL,new_run_id
    from rehearsal.stage29.remote_rpc import serve
    from rehearsal.stage29.tick_ledger import DDL as TICK_DDL
    from rehearsal.stage29.capture_delta import install_capture_guards
    from rehearsal.stage27.verify import database_fingerprint
    assert not os.getenv("CF_D1_API_TOKEN") and not os.getenv("CF_ACCOUNT_ID")
    command,folder,*args=sys.argv[1:];root=Path(folder)
    if command=="prepare":
        root.mkdir(exist_ok=False)
        a_path,b_path=map(Path,args)
        with contextlib.closing(dbopen(a_path,True)) as a,contextlib.closing(dbopen(b_path,True)) as b,contextlib.closing(dbopen(root/"baseline.sqlite")) as baseline:
            before=database_fingerprint(a);a.backup(baseline)
            client=LocalDB(baseline);install(client,ORIGINAL);freeze(client,ORIGINAL,"stage29-fixture","2026-12-12T12:00:00Z")
            meta,fp=schema_metadata(client)
            cfg={"version":1,"cut_id":"stage29-fixture","epoch":1,"schema_digest":fp,"bindings":{r:{"id":str(uuid.uuid4()),"name":"bir-overlay-fixture-"+r} for r in ("baseline",*ROLES)}}
            clients={"baseline":client};over={}
            for role in ROLES:
                db=LocalDB(dbopen(root/(role+".sqlite")));initialize(db,meta,role)
                db.batch([("CREATE TABLE overlay_identity(id INTEGER PRIMARY KEY CHECK(id=1),role TEXT NOT NULL,cut_id TEXT NOT NULL,schema_digest TEXT NOT NULL)",[]),("INSERT INTO overlay_identity VALUES(1,?,?,?)",[role,cfg["cut_id"],fp])])
                clients[role]=db;over[role]=Overlay(client,db,meta,role)
            seed(a,b,over,meta)
            gate=RemoteGate(clients["shared"]);gate.initialize();clients["shared"].execute(SCOPED_GATE_DDL);clients["shared"].execute(TICK_DDL);install_capture_guards(clients["shared"])
            gate.close(0)
            if os.getenv("STAGE29_INSTALL_NATIVE_GUARDS")=="1":
                from rehearsal.stage29.install_native_guards import install as install_native
                plan=install_native(clients,cfg)
                result=install_native(clients,cfg,apply=True)
                assert plan["missing"]==result["missing"] and sum(result["guard_counts"].values())>0
                assert not any(install_native(clients,cfg)["missing"].values())
                print("STAGE29_GUARD_INSTALL "+json.dumps(result,sort_keys=True),flush=True)
            gate.switch(0,"overlay",roles_verified=True,backup_verified=True,quota_verified=True,all_writers_routed=True)
            if os.getenv("STAGE29_INSTALL_NATIVE_GUARDS")=="1":
                try:install_native(clients,cfg,apply=True)
                except RuntimeError:pass
                else:raise AssertionError("Native guard installation allowed while gate open")
            rt=Runtime(cfg,clients);rt.acquire(new_run_id("bir"))
            other=Runtime(cfg,clients)
            try:other.acquire(new_run_id("nightly"))
            except Exception:pass
            else:raise AssertionError("Overlapping Bir jobs allowed")
            other.acquire(new_run_id("bridge"));other.release()
            # Wrong identity must be rejected before admission, without a
            # fallback to writing the legacy database.
            bad=json.loads(json.dumps(cfg));bad["schema_digest"]="0"*64
            try:Runtime(bad,clients)
            except RuntimeError:pass
            else:raise AssertionError("Mismatched fingerprint accepted")
            rt.release()
            # Ambiguous write acknowledgement must retain an owner.
            rt.acquire(new_run_id("alerts"));clients["ads"].uncertain_write=True
            try:rt.release()
            except RuntimeError:pass
            else:raise AssertionError("Uncertain write owner released")
            assert any(o["run_id"]==rt.owner for o in gate.state()[1])
            clients["ads"].uncertain_write=False;rt.release()
            assert gate.state()[1]==[]
            assert database_fingerprint(a)==before
            for role in ROLES:
                clients[role].c.execute("PRAGMA wal_checkpoint(TRUNCATE)");clients[role].c.close()
            baseline.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            (root/"config.json").write_text(json.dumps(cfg))
            print("STAGE29_RUNTIME_IDENTITY "+json.dumps({"sealed_baseline":True,"four_roles":True,"matching_scope_blocked":True,"different_scope_allowed":True,"mismatched_fingerprint_blocked":True,"uncertain_owner_retained":True,"original_unchanged":True}),flush=True)
    elif command=="serve":
        kind=args[0]
        cfg=json.loads((root/"config.json").read_text())
        cls=LocalDB
        if os.getenv("STAGE29_LOCAL_METER")=="1":
            from rehearsal.stage29.quota_replay import Meter
            cls=Meter
        clients={"baseline":cls(dbopen(root/"baseline.sqlite",True))}
        clients.update({role:cls(dbopen(root/(role+".sqlite"))) for role in ROLES})
        try:
            rt=Runtime(cfg,clients)
            if not serve(rt,sys.stdin,sys.stdout,kind):raise RuntimeError("Fixture owner retained")
        finally:
            for db in clients.values():db.c.close()
    else:raise ValueError("Unknown fixture command")
if __name__=="__main__":main()
