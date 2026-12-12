"""Verify sparse runtime on two pinned real snapshots, real workers and alerts."""
import contextlib, collections, gzip, hashlib, io, json, os, shutil, subprocess, sys, tempfile
from pathlib import Path
from datetime import datetime,timezone,timedelta
def no_archive(*a,**k):raise RuntimeError("External archive access forbidden")
def parse(x):return datetime.fromisoformat(x.replace("Z","+00:00"))
def same(a,b):
    return collections.Counter(json.dumps(x,ensure_ascii=False,sort_keys=True,default=str) for x in a)==collections.Counter(json.dumps(x,ensure_ascii=False,sort_keys=True,default=str) for x in b)
def setup(a,b,dbs,meta):
    total=0
    for role,ts in groups_for(a).items():
        db=dbs[role].delta.c
        for t in ts:
            m=meta[t];cols,pk=m["cols"],m["pk"];idx=[cols.index(k) for k in pk]
            for change,row in compare_rows(ordered(a,t,pk),ordered(b,t,pk),idx):
                if change=="delete":
                    assert t not in APPEND
                    db.execute(values_sql(tomb(t),pk),key_for(row,idx))
                else:db.execute(values_sql(t,cols),row)
                total+=1
            if m["seq"] is not None:db.execute("UPDATE sqlite_sequence SET seq=? WHERE name=?",(sequence_map(b)[t],t))
        db.commit()
    assert total==4712
    return total
def main():
    a_path,b_path=map(Path,sys.argv[1:3])
    with contextlib.closing(dbopen(a_path,True)) as a,contextlib.closing(dbopen(b_path,True)) as b,tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp);base,dbs=open_local(root,a_path,create=True);meta=metadata(base);groups=groups_for(a)
        af=database_fingerprint(a);bf=database_fingerprint(b)
        for role,ts in groups.items():
            for t in ts:assert dbs[role].delta.query("SELECT COUNT(*) AS n FROM "+q(t))[0]["n"]==0
        setup(a,b,dbs,meta)
        paths={r:root/(r+".sqlite") for r in ROLES}
        # Verify exact complete reconstruction directly from independent files.
        fp=reconstruct(a,paths,groups,b,root/"combined.sqlite")
        assert fp==bf
        clock=max(parse(b.execute("SELECT MAX(checked_at) FROM bir_scans WHERE status='ok'").fetchone()[0]),parse(b.execute("SELECT MAX(last_success_at) FROM kufar_bridge_state").fetchone()[0]))
        class Frozen(datetime):
            @classmethod
            def now(cls,tz=None):return clock.astimezone(tz) if tz else clock.replace(tzinfo=None)
        reference.datetime=candidate.datetime=Frozen
        old=LocalDB(b);new=candidate.history_db(bir_db=dbs["bir"],ads_db=dbs["ads"],bridge_db=dbs["bridge"])
        def snap_sig(items,key):
            return sorted((repr(x) for x in items))
        x,y=reference.load_bir_snapshot(old),candidate.load_bir_snapshot(new)
        assert x[1]==y[1] and snap_sig(x[0],None)==snap_sig(y[0],None)
        profiles=old.query("SELECT profile_id,contact_names FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id")
        assert same(profiles,new.query("SELECT profile_id,contact_names FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id"))
        active=0
        for p in profiles:
            pid=p["profile_id"];x,y=reference.load_kufar_profile_snapshot(old,pid),candidate.load_kufar_profile_snapshot(new,pid)
            assert x[1]==y[1] and snap_sig(x[0],None)==snap_sig(y[0],None);active+=len(x[0])
        assert active==5917
        old_sql=Path("notifications/price_alerts.py").read_text().split('rows = db.query("""',1)[1].split('"""',1)[0].replace("julianday('now')","julianday(?)")
        windows={}
        for hours in (1,24,168):
            since=(clock-timedelta(hours=hours)).isoformat()
            x=old.query(old_sql,[since,since,since,clock.isoformat(),clock.isoformat()])
            y=read_changed_matches(dbs["ads"],dbs["bir"],dbs["bridge"],since,clock.isoformat())
            assert same(x,y)
            windows[str(hours)]=len(y)
        print("OVERLAY_READS "+json.dumps({"initial_data_rows":0,"real_delta_rows":4712,"tables":17,"profiles":len(profiles),"active_ads":active,"alert_windows":windows,"metrics":report(dbs)},sort_keys=True),flush=True)
        # Controlled actual notification logic, including tombstone of baseline
        # alert state and duplicate prevention, using the reconstructed monolith
        # as reference. No real Telegram transport.
        with contextlib.closing(dbopen(root/"combined.sqlite")) as c:
            old=LocalDB(c)
            chosen=old.query("""SELECT k.ad_id,p.proposed_bir_id AS bir_id,k.price_eur,
               json_extract(b.detail_json,'$.Rassrochka10_cena') AS bir_price
            FROM kufar_ads_live k JOIN kufar_match_proposals p ON p.ad_id=k.ad_id
            JOIN bir_objects b ON b.id=p.proposed_bir_id LEFT JOIN kufar_reference_snapshot r ON r.ad_id=k.ad_id
            WHERE k.present=1 AND b.present=1 AND p.level='ADDRESS_UNIQUE'
            AND (r.bir_id IS NULL OR r.bir_id=p.proposed_bir_id)
            AND json_extract(b.detail_json,'$.Rassrochka10_cena')>100 AND json_extract(b.detail_json,'$.status')='Свободен'
            AND json_type(k.raw_json,'$._radar_raw_ref') IS NULL AND k.price_eur>0 ORDER BY k.ad_id LIMIT 3""")
            assert len(chosen)==3
            dayclock=clock.replace(hour=9,minute=0,second=0,microsecond=0)
            stamp=(dayclock-timedelta(minutes=1)).isoformat();since=(dayclock-timedelta(minutes=2)).isoformat()
            for item,delta in zip(chosen,(-100,0,100)):
                aid,bid=item["ad_id"],item["bir_id"];price=float(item["bir_price"])+delta
                for d in (old,dbs["ads"]):
                    d.execute("UPDATE kufar_ads_live SET price_eur=?,observed_at=? WHERE ad_id=?",[price,stamp,aid])
                    d.execute("INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)",[aid,stamp,"field_changed","price_eur",str(item["price_eur"]),str(price),"overlay-controlled"])
                for d in (old,dbs["bir"]):d.execute("UPDATE bir_objects SET detail_fetched_at=? WHERE id=?",[stamp,bid])
                for d in (old,dbs["bridge"]):d.execute("DELETE FROM kufar_price_alert_state WHERE ad_id=?",[aid])
            x=old.query(old_sql,[since,since,since,dayclock.isoformat(),dayclock.isoformat()])
            y=read_changed_matches(dbs["ads"],dbs["bir"],dbs["bridge"],since,dayclock.isoformat())
            assert same(x,y)
            states={r["ad_id"]:r["review_status"] for r in y}
            assert [states[x["ad_id"]] for x in chosen]==["PRICE_REVIEW","NO_PRICE_GAP","PRICE_HIGHER"]
            for row in dbs["bridge"].query("SELECT id FROM kufar_price_alert_queue WHERE status='pending'"):
                dbs["bridge"].execute("UPDATE kufar_price_alert_queue SET status='sent' WHERE id=?",[row["id"]])
            dbs["shared"].execute("UPDATE service_state SET value=? WHERE key='price_alerts_last_checked'",[since])
            class Owner:
                def get_state(self,k):return "overlay-test"
            class Fake:
                def __init__(self):self.sent=0
                def send(self,*a,**k):self.sent+=1;return {"ok":True}
            fake=Fake()
            kw=dict(owner_db=Owner(),ads_db=dbs["ads"],bir_db=dbs["bir"],bridge_db=dbs["bridge"],shared_db=dbs["shared"],telegram_factory=lambda:fake,clock=dayclock)
            with contextlib.redirect_stdout(io.StringIO()):
                r1=alerts.main(**kw)
                dbs["shared"].execute("UPDATE service_state SET value=? WHERE key='price_alerts_last_checked'",[since])
                r2=alerts.main(**kw)
            assert r1["queued"]>=1 and r1["sent"]>=1 and r2["queued"]==r2["sent"]==0
            print("OVERLAY_ALERTS "+json.dumps({"statuses":list(states[x["ad_id"]] for x in chosen),"queued":r1["queued"],"mock_delivered":r1["sent"],"duplicates":r2["queued"],"real_messages":0}),flush=True)
        # Force a revision collision after a valid prior write: entire physical
        # transaction must roll back, not overwrite a newer delta.
        d=dbs["shared"];rev=d.rev()
        d.delta.batch([("UPDATE overlay_revision SET rev=?,expected=? WHERE id=1",[rev+1,rev])])
        try:d.delta.batch([("UPDATE overlay_revision SET rev=?,expected=? WHERE id=1",[rev+1,rev]),("DELETE FROM service_state",[])])
        except Exception:pass
        else:raise AssertionError("Stale revision accepted")
        assert d.rev()==rev+1
        for d in dbs.values():d.delta.c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        close_local(base,dbs)
        r=subprocess.run(["node","rehearsal/stage28/overlay_collectors.mjs",str(root),clock.isoformat(),str(a_path.resolve())],capture_output=True,text=True)
        if r.returncode:
            print(r.stderr[-4000:],flush=True);raise RuntimeError("Overlay collector integration failed")
        for l in r.stdout.splitlines():
            if l.startswith("STAGE28_OVERLAY_"):print(l,flush=True)
        # Independently encrypt and restore every sparse physical file, with
        # tombstones, sequence values, revision and pending state intact.
        key=rsa.generate_private_key(public_exponent=65537,key_size=3072);pub=key.public_key().public_numbers()
        recipient={"id":"local-test","n":b64(pub.n.to_bytes(384,"big")),"e":b64(pub.e.to_bytes(3,"big"))}
        restored=root/"restored";restored.mkdir();roles={}
        for role,path in paths.items():
            with contextlib.closing(dbopen(path)) as d:
                d.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                expected=database_fingerprint(d)
            raw=path.read_bytes()
            blob,m=seal(gzip.compress(raw),{"role":role,"kind":"sparse-delta","base_fingerprint":sha(canonical(af))},[recipient])
            meta2,payload=recover(blob,key)
            assert meta2==m and gzip.decompress(payload)==raw
            dest=restored/path.name;dest.write_bytes(raw)
            with contextlib.closing(dbopen(dest,True)) as d:assert database_fingerprint(d)==expected
            roles[role]={"bytes":len(raw),"rows":expected["rows"]}
        # Reopen restored overlay and ensure all base-backed reads still work.
        base,dbs=open_local(restored,a_path)
        assert dbs["ads"].query("SELECT COUNT(*) AS n FROM pending_proposals")[0]["n"]==0
        assert dbs["bir"].query("SELECT COUNT(*) AS n FROM bir_objects WHERE present=1")[0]["n"]==1049
        close_local(base,dbs)
        assert database_fingerprint(a)==af and database_fingerprint(b)==bf
        print("OVERLAY_FINAL "+json.dumps({"source_unchanged":True,"roles_restored":roles,"independent_key_restore":True,"revision_conflict_rolled_back":True,"production_writes":0,"actual_collectors_local":True,"remote_runtime_deployed":False},sort_keys=True),flush=True)
if __name__=="__main__":
    # Optional rehearsal dependencies must not affect regular pytest collection.
    from cryptography.hazmat.primitives.asymmetric import rsa
    from rehearsal.stage28.overlay_runtime import LocalDB, Overlay,metadata, initialize,ROLES,values_sql,tomb,APPEND
    from rehearsal.stage28.overlay_rpc import open_local,close_local,report
    from rehearsal.stage28.overlay_proof import ordered,compare_rows,key_for,reconstruct
    from rehearsal.stage28.cutover_rehearsal import dbopen,groups_for,sequence_map,full_view_fingerprints
    from rehearsal.stage27.verify import database_fingerprint,q
    from rehearsal.stage27.envelope import seal,recover,b64,sha,canonical
    from rehearsal.stage24 import source_snapshot as candidate,price_alerts as alerts
    from rehearsal.stage24.split_reads import read_changed_matches
    from radar import source_snapshot as reference,raw_payload
    assert not os.getenv("CF_D1_API_TOKEN")
    raw_payload.read_archived_payload=no_archive
    main()
