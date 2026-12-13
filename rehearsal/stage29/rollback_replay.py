"""Independent sparse rollback: restore original immutable baseline plus all
new physical databases, never write back into the nearly full baseline.

The original 17 tables are reconstructed locally for exact comparison.
Additional queue/version/tombstone state is validated separately and retained.
"""
import contextlib, gzip, json, os, sys, tempfile
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric import rsa
from rehearsal.stage28.overlay_rpc import open_local,close_local
from rehearsal.stage28.overlay_runtime import metadata,APPEND
from rehearsal.stage28.overlay_proof import merged_rows
from rehearsal.stage28.cutover_rehearsal import dbopen,groups_for,ddl_for,colinfo,sequence_map,set_sequence,statement
from rehearsal.stage27.verify import database_fingerprint,q
from rehearsal.stage27.envelope import seal,recover,b64,sha,canonical
from rehearsal.stage29.quota_replay import seed

def reconstruct_from_delta(base,paths,groups,target):
    # Sequence values come from the restored delta, NOT an expected reference.
    with contextlib.closing(dbopen(target)) as d:
        for role,ts in groups.items():
            with contextlib.closing(dbopen(paths[role],True)) as overlay:
                for t in ts:
                    cols,_=colinfo(base,t)
                    d.execute(ddl_for(base,"table",t)[0])
                    d.executemany(statement(t,cols),merged_rows(base,overlay,t))
                    for ddl in ddl_for(base,"index",t):d.execute(ddl)
                    set_sequence(d,t,sequence_map(overlay))
                    for ddl in ddl_for(base,"trigger",t):d.execute(ddl)
                    d.commit()
        views=dict(base.execute("SELECT name,sql FROM sqlite_schema WHERE type='view'"))
        for name in sorted(views,key=lambda x:x!="bir_current_residential"):d.execute(views[name])
        d.commit()
        return database_fingerprint(d)
def main():
    assert not os.getenv("CF_D1_API_TOKEN")
    ap,bp=map(Path,sys.argv[1:3])
    with contextlib.closing(dbopen(ap,True)) as a,contextlib.closing(dbopen(bp,True)) as b,tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp);base,dbs=open_local(root,ap,create=True);meta=metadata(base);groups=groups_for(a)
        af=database_fingerprint(a);bf=database_fingerprint(b)
        seed(a,b,dbs,meta)
        ref=dbopen(root/"ref.sqlite");b.backup(ref)
        # Controlled new price history after cutover, plus actual base record
        # deletion in a disposable reference. No real record is deleted.
        aid=ref.execute("SELECT ad_id FROM kufar_ads_live WHERE present=1 AND price_eur>0 ORDER BY ad_id LIMIT 1").fetchone()[0]
        dead=ref.execute("SELECT ad_id FROM kufar_ads_live WHERE ad_id<>? ORDER BY ad_id LIMIT 1",(aid,)).fetchone()[0]
        p=[123456,"2026-12-12T10:00:00Z",aid]
        stmts=[("UPDATE kufar_ads_live SET price_eur=?,observed_at=? WHERE ad_id=?",p),
               ("INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)",[aid,p[1],"field_changed","price_eur","100","123456","stage29-fixture"]),
               ("DELETE FROM kufar_ads_live WHERE ad_id=?",[dead])]
        with ref:
            for s,p in stmts:ref.execute(s,p)
        dbs["ads"].batch(stmts)
        dbs["ads"].execute("INSERT INTO pending_proposals(ad_id,version,payload) VALUES(?,?,?)",[aid,"2026-12-12T10:00:00Z","{}"])
        dbs["bridge"].execute("INSERT INTO proposal_applied_versions(ad_id,version) VALUES(?,?)",[aid,"2026-12-12T09:00:00Z"])
        expected=database_fingerprint(ref);ref.close()
        for d in dbs.values():d.delta.c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        close_local(base,dbs)
        key=rsa.generate_private_key(public_exponent=65537,key_size=3072);pub=key.public_key().public_numbers()
        recipient={"id":"local-rollback-test","n":b64(pub.n.to_bytes(384,"big")),"e":b64(pub.e.to_bytes(3,"big"))}
        restored=root/"restore";restored.mkdir();paths={r:root/(r+".sqlite") for r in groups};all_paths={"baseline":ap,**paths}
        for role,path in all_paths.items():
            raw=path.read_bytes()
            blob,m=seal(gzip.compress(raw,compresslevel=3),{"role":role,"base_fingerprint":sha(canonical(af))},[recipient])
            m2,payload=recover(blob,key);assert m2==m
            data=gzip.decompress(payload);assert sha(data)==sha(raw)
            (restored/(role+".sqlite")).write_bytes(data)
        with contextlib.closing(dbopen(restored/"baseline.sqlite",True)) as rb:
            assert database_fingerprint(rb)==af
            actual=reconstruct_from_delta(rb,{r:restored/(r+".sqlite") for r in groups},groups,root/"combined.sqlite")
            assert actual==expected
        rb,over=open_local(restored,restored/"baseline.sqlite")
        assert over["ads"].query("SELECT ad_id FROM kufar_ads_live WHERE ad_id=?",[dead])==[]
        assert over["ads"].query("SELECT price_eur FROM kufar_ads_live WHERE ad_id=?",[aid])==[{"price_eur":123456.0}]
        assert over["ads"].query("SELECT COUNT(*) AS n FROM pending_proposals")[0]["n"]==1
        assert over["bridge"].query("SELECT COUNT(*) AS n FROM proposal_applied_versions")[0]["n"]==1
        close_local(rb,over)
        assert database_fingerprint(a)==af and database_fingerprint(b)==bf
        print("STAGE29_ROLLBACK "+json.dumps({"restored_files":5,"original_tables_matched":len(actual["tables"]),"rows":actual["rows"],"new_history_preserved":True,"deletion_preserved":True,"pending_proposals_preserved":1,"applied_versions_preserved":1,"sequences_preserved":True,"immutable_baseline_unchanged":True,"production_writes":0,"remote_live_rollback_verified":False}),flush=True)
if __name__=="__main__":main()
