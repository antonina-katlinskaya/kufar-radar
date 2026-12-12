"""Exercise final anchor creation before gate activation on isolated real backup data."""
def main():
    import contextlib,json,sys,tempfile
    from pathlib import Path
    from cryptography.hazmat.primitives.asymmetric import rsa
    from rehearsal.stage27.envelope import b64
    from rehearsal.stage28.overlay_runtime import LocalDB,ROLES
    from rehearsal.stage28.cutover_rehearsal import dbopen
    from rehearsal.stage29.runtime_entry import Runtime
    from rehearsal.stage29.finalize_inactive_roles import finalize
    from rehearsal.stage29.prepare_inactive_roles import prepare
    from rehearsal.stage29.baseline_freeze import install,freeze
    from rehearsal.stage29.runtime_entry import ORIGINAL
    from rehearsal.stage29.final_anchor import build,check_closed
    from rehearsal.stage29.sparse_checkpoint import load_anchor_manifest
    from rehearsal.stage29.verify_final_anchor_windows import verify_files
    import uuid
    source,archive=map(Path,sys.argv[1:3])
    with tempfile.TemporaryDirectory() as t,contextlib.ExitStack() as stack:
        root=Path(t)
        def local(path):
            return LocalDB(stack.enter_context(contextlib.closing(dbopen(path))))
        clients={r:local(root/(r+".sqlite")) for r in ("baseline",*ROLES)}
        with contextlib.closing(dbopen(source,True)) as src:src.backup(clients["baseline"].c)
        prepare(clients)
        install(clients["baseline"],ORIGINAL);freeze(clients["baseline"],ORIGINAL,"test-final-anchor","2026-12-12T12:00:00Z")
        clients["baseline"].c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        bindings={r:{"id":str(uuid.uuid4()),"name":"bir-overlay-fixture-"+r} for r in clients}
        cfg=finalize(clients,bindings,"test-final-anchor",apply=True)["config"]
        rt=Runtime(cfg,clients)
        k=rsa.generate_private_key(public_exponent=65537,key_size=3072)
        p=k.public_key().public_numbers()
        rec=[{"id":"test-final","n":b64(p.n.to_bytes(384,"big")),"e":b64(p.e.to_bytes(3,"big"))}]
        before=check_closed(rt)
        out=root/"anchor"
        report=build(rt,root/"baseline.sqlite",archive,rec,out)
        m,_=load_anchor_manifest(out,report["anchor_sha256"])
        verified=verify_files(out,report["anchor_sha256"],k)
        assert verified["seal_verified"] and verified["archive_rows"]==3500 and verified["archive_packets"]==18
        assert not list(out.glob("final-anchor-restore-*"))
        assert before==check_closed(rt)
        rt.gate.switch(0,"overlay",roles_verified=True,backup_verified=True,quota_verified=True,all_writers_routed=True)
        try:check_closed(rt)
        except RuntimeError:pass
        else:raise AssertionError("Open gate accepted")
        print("STAGE29_FINAL_ANCHOR_TEST "+json.dumps({**report,"independent_decrypt":True,"open_gate_rejected":True,"production_writes":0}),flush=True)
if __name__=="__main__":main()
