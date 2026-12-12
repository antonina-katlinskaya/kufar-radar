"""Verify independent recurring checkpoint on real baseline and 18 archive packets."""
def main():
    import contextlib,gzip,json,os,sys,shutil,tempfile
    from pathlib import Path
    from cryptography.hazmat.primitives.asymmetric import rsa
    from rehearsal.stage27.envelope import b64,sha,canonical
    from rehearsal.stage27.verify import database_fingerprint
    from rehearsal.stage28.overlay_runtime import LocalDB,ROLES
    from rehearsal.stage29.runtime_entry import Runtime,new_run_id
    from rehearsal.stage29.sparse_checkpoint import write_anchor,write_delta,restore,open_db
    from rehearsal.stage29.tick_ledger import claim,release_tick
    from rehearsal.stage28.cutover_rehearsal import groups_for
    from rehearsal.stage28.overlay_proof import merged_rows,ordered
    assert not os.getenv("CF_D1_API_TOKEN") and not os.getenv("CF_ACCOUNT_ID")
    root,archive,reference=map(Path,sys.argv[1:4])
    cfg=json.loads((root/"config.json").read_text())
    paths={r:root/(r+".sqlite") for r in ROLES}
    packets=[(r["metadata"],gzip.compress(canonical(r["packet"]))) for r in json.loads((archive/"packets.json").read_bytes())]
    archives={"bir-raw-history-01":archive/"bir-raw-history-01.sqlite"}
    def recipient(k,i):
        p=k.public_key().public_numbers()
        return {"id":i,"n":b64(p.n.to_bytes(384,"big")),"e":b64(p.e.to_bytes(3,"big"))}
    def rejected(f):
        try:f()
        except (ValueError,RuntimeError,AssertionError):return
        raise AssertionError("Invalid checkpoint accepted")
    with tempfile.TemporaryDirectory() as temp:
        t=Path(temp);k1=rsa.generate_private_key(public_exponent=65537,key_size=3072);k2=rsa.generate_private_key(public_exponent=65537,key_size=3072)
        rec=[recipient(k1,"fixture-one"),recipient(k2,"fixture-two")]
        am=write_anchor(root/"baseline.sqlite",archives,packets,cfg,rec,t/"anchor")
        anchor_sha=sha((t/"anchor/manifest.json").read_bytes())
        stamp="2026-12-12T12:00:00Z"
        dm=write_delta(paths,cfg,t/"anchor",anchor_sha,rec,t/"delta1",stamp)
        first=restore(t/"anchor",anchor_sha,t/"delta1",k1,t/"restored1")
        assert first["physical_files"]==6 and first["archive_rows"]==3500
        # Exact logical union before subsequent writes must equal the second
        # real snapshot, not merely have the same count.
        with contextlib.closing(open_db(t/"restored1/baseline.sqlite")) as b,contextlib.closing(open_db(reference)) as ref:
            groups=groups_for(ref);total=0
            from rehearsal.stage28.cutover_rehearsal import colinfo
            for role,ts in groups.items():
                with contextlib.closing(open_db(t/"restored1"/(role+".sqlite"))) as delta:
                    for table in ts:
                        _,pk=colinfo(ref,table)
                        a=list(merged_rows(b,delta,table));c=list(ordered(ref,table,pk))
                        assert a==c,table
                        total+=len(a)
            assert total==590309
        # Recovered sparse analytics must reproduce every original view,
        # without reading the full live history across D1.
        from rehearsal.stage29.analytics_from_checkpoint import build
        from rehearsal.stage28.cutover_rehearsal import full_view_fingerprints,dbopen
        build(t/"restored1",t/"analytics.sqlite")
        with contextlib.closing(open_db(reference)) as rr,contextlib.closing(dbopen(t/"analytics-reference.sqlite")) as control:
            rr.backup(control)
            now=rr.execute("SELECT MAX(checked_at) FROM bir_scans WHERE status='ok'").fetchone()[0]
            left=full_view_fingerprints(control,now)
        with contextlib.closing(dbopen(t/"analytics.sqlite")) as analytical:
            right=full_view_fingerprints(analytical,now)
        assert left==right
        print("STAGE29_CHECKPOINT_ANALYTICS "+json.dumps({"views":{k:v["rows"] for k,v in right.items()},"all_fingerprints_equal":True,"live_d1_reads":0,"production_writes":0}),flush=True)
        # A subsequent checkpoint must include durable queue, version, tick
        # ledger and new deletion marker, without copying old history again.
        import pysqlite3 as sqlite
        clients={"baseline":LocalDB(open_db(root/"baseline.sqlite"))}
        clients.update({r:LocalDB(sqlite.connect(str(p))) for r,p in paths.items()})
        try:
            rt=Runtime(cfg,clients);rt.acquire(new_run_id("bridge"))
            tick=claim(rt,"bridge","2026-12-12T12:02:00Z")
            rt.role("ads").execute("INSERT INTO pending_proposals(ad_id,version,payload) VALUES(?,?,?)",["checkpoint-test",stamp,"{}"])
            rt.role("bridge").execute("INSERT INTO proposal_applied_versions(ad_id,version) VALUES(?,?)",["checkpoint-test",stamp])
            # An active owner must block capture; never publish partial data.
            for c in clients.values():c.c.commit()
            rejected(lambda:write_delta(paths,cfg,t/"anchor",anchor_sha,rec,t/"active",stamp))
            assert not (t/"active").exists()
            release_tick(rt,tick,True)
            for c in clients.values():c.c.commit()
        finally:
            for c in clients.values():c.c.close()
        dm2=write_delta(paths,cfg,t/"anchor",anchor_sha,rec,t/"delta2","2026-12-12T12:15:00Z")
        second=restore(t/"anchor",anchor_sha,t/"delta2",k2,t/"restored2")
        assert second["state"]["pending_proposals"]==second["state"]["applied_versions"]==1
        assert second["state"]["ticks"]=={"completed":1}
        assert sha((t/"anchor/manifest.json").read_bytes())==anchor_sha
        assert not any(x["name"]=="baseline.krb" for x in dm2["files"])
        # Tampering, missing role and wrong anchor must not produce a usable
        # partial output directory.
        rejected(lambda:write_delta({r:p for r,p in paths.items() if r!="shared"},cfg,t/"anchor",anchor_sha,rec,t/"missing",stamp))
        rejected(lambda:restore(t/"anchor","0"*64,t/"delta2",k2,t/"wrong"))
        asset=t/"delta2/ads.krb";old=asset.read_bytes();asset.write_bytes(old[:-1]+bytes([old[-1]^1]))
        rejected(lambda:restore(t/"anchor",anchor_sha,t/"delta2",k2,t/"corrupt"))
        assert not (t/"corrupt").exists();asset.write_bytes(old)
        # Exercise the actual recurring driver, with read-only handles and
        # a current-day conservative quota allowance. No external API used.
        from rehearsal.stage29.daily_checkpoint import checkpoint,allowance
        from rehearsal.stage29.capture_delta import CaptureBudget
        from datetime import datetime,timezone
        today=datetime.now(timezone.utc).date().isoformat()
        usage={"read":3940145,"write":67480,"date":today}
        clients={r:LocalDB(open_db(p)) for r,p in {"baseline":root/"baseline.sqlite",**paths}.items()}
        try:
            rt=Runtime(cfg,clients)
            before={r:database_fingerprint(c.c) for r,c in clients.items()}
            rejected(lambda:checkpoint(rt,t/"anchor",anchor_sha,rec,t/"quota-refused",{"read":4499500,"write":67480,"date":today}))
            assert not (t/"quota-refused").exists()
            rejected(lambda:allowance({"read":0,"write":90000,"date":today},100000))
            rejected(lambda:allowance({"read":0,"write":0,"date":"2000-01-01"},100000))
            daily=checkpoint(rt,t/"anchor",anchor_sha,rec,t/"daily",usage)
            assert daily["assets"]==5 and daily["capture_reads"]<=daily["read_allowance"]
            assert restore(t/"anchor",anchor_sha,t/"daily",k1,t/"daily-restore")["state"]==second["state"]
            assert before=={r:database_fingerprint(c.c) for r,c in clients.items()}
            print("STAGE29_DAILY_DRIVER "+json.dumps({**daily,"quota_refusal_verified":True,"stale_usage_rejected":True,"restore_verified":True,"all_source_files_unchanged":True}),flush=True)
        finally:
            for c in clients.values():c.c.close()
        print("STAGE29_SPARSE_CHECKPOINT "+json.dumps({"archive_rows":3500,"archive_packets":18,"logical_rows_verified":total,"physical_files":second["physical_files"],"anchor_assets":len(am["files"]),"daily_assets":len(dm2["files"]),"baseline_repeated_in_daily":False,"anchor_ciphertext_bytes":sum(x["bytes"] for x in am["files"]),"daily_ciphertext_bytes":sum(x["bytes"] for x in dm2["files"]),"independent_keys":2,"pending_and_versions_preserved":True,"tick_ledger_preserved":True,"active_capture_rejected":True,"corrupt_restore_rejected":True,"production_writes":0},sort_keys=True),flush=True)
if __name__=="__main__":main()
