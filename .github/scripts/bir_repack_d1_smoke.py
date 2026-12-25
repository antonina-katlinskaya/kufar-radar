"""Explicit test-only smoke test. Never touches production tables."""
from bir_repack_rehearsal import D1, SOURCE, TARGET, STATE
from bir_repack_schema import OLD,switch_sql,guard
from bir_repack_checkpoint import STATE as VERIFY_STATE,setup as checkpoint_setup,reset as checkpoint_reset,step as checkpoint_step
from bir_repack_controller import execute
import json
from bir_repack_online_verify import STATE as ONLINE_STATE,setup_sql as online_setup,step_sql as online_step,cutover_sql as online_cutover
from bir_repack_dirty import DIRTY,setup_sql as dirty_setup,drain_sql,empty_guard_sql
from bir_repack_bounded_verify import verify_page
from bir_repack_epoch import EPOCH,setup_epoch,version,epoch_guard

def check(condition):
    if not condition:
        raise RuntimeError("Smoke assertion failed")

def main():
    db=D1()
    check(execute(db,"status")["phase"]=="empty")
    try:
        check(execute(D1(),"setup")["phase"]=="copy")
        db=D1()
        for start in range(1,401,50):
            D1().query(f"WITH RECURSIVE n(i) AS (SELECT {start} UNION ALL SELECT i+1 FROM n WHERE i<{start+49}) INSERT INTO {SOURCE}(ad_id,profile_id,observed_at,raw_json,first_seen,last_seen) SELECT printf('%03d',i),'p','t',hex(randomblob(1000)),'t','t' FROM n")
        for start in range(1,401,100):
            D1().query(f"DELETE FROM {TARGET} WHERE ad_id BETWEEN ? AND ?",(f"{start:03d}",f"{start+99:03d}"))
        check(execute(D1(),"copy")["more"])
        D1().query(f"UPDATE {SOURCE} SET raw_json='during' WHERE ad_id IN ('010','300')")
        check(execute(D1(),"copy")["more"])
        check(not execute(D1(),"copy")["more"])
        check(execute(D1(),"verify")["missing"]==0)
        D1().query(setup_epoch())
        initial_epoch=version(D1())
        cursor=None
        checked=reads=writes=peak_reads=0
        while True:
            verifier=D1()
            page=verify_page(verifier,cursor)
            checked+=page["checked"]
            reads+=verifier.reads
            writes+=verifier.writes
            peak_reads=max(peak_reads,verifier.reads)
            if page["done"]: break
            cursor=page["cursor"]
        check(checked==400 and writes==0)
        check(version(D1())==initial_epoch)
        D1().query(epoch_guard(initial_epoch))
        print(json.dumps({"bounded_verified":checked,"reads":reads,"writes":writes,"peak_page_reads":peak_reads}))
        mutation=D1()
        mutation.query(f"DELETE FROM {TARGET} WHERE ad_id='001'")
        check(version(D1())>initial_epoch)
        try:
            D1().query(epoch_guard(initial_epoch))
        except Exception as exc:
            import urllib.error
            check(isinstance(exc,urllib.error.HTTPError) and exc.code==400)
        else:
            raise RuntimeError('Stale epoch accepted')
        check(not D1().query("SELECT name FROM sqlite_schema WHERE name='repack_v2_epoch_guard'"))
        print(json.dumps({'epoch_guard_verified':True,'mutation_reads':mutation.reads,'mutation_writes':mutation.writes}))
        try:
            verify_page(D1())
        except RuntimeError as exc:
            check(str(exc)=="Verification mismatch")
        else:
            raise RuntimeError("Missing row not detected")
        D1().query(f"INSERT INTO {TARGET} SELECT * FROM {SOURCE} WHERE ad_id='001'")
        # Stale verification must reject the actual switch in the same transaction.
        try:
            D1().query(epoch_guard(initial_epoch)+switch_sql())
        except Exception as exc:
            import urllib.error
            check(isinstance(exc,urllib.error.HTTPError) and exc.code==400)
        else:
            raise RuntimeError("Stale switch accepted")
        check(execute(D1(),"status")["phase"]=="copy")
        D1().query(dirty_setup())
        mutation=D1()
        mutation.query(f"UPDATE {SOURCE} SET raw_json='dirty update' WHERE ad_id='010'")
        D1().query(f"DELETE FROM {SOURCE} WHERE ad_id='020'")
        D1().query(f"INSERT INTO {SOURCE}(ad_id,profile_id,observed_at,raw_json,first_seen,last_seen) VALUES('401','p','t','new','t','t')")
        check(D1().query(f"SELECT count(*) n FROM {DIRTY}")[0]["n"]==3)
        try:
            D1().query(empty_guard_sql())
        except Exception as exc:
            import urllib.error
            check(isinstance(exc,urllib.error.HTTPError) and exc.code==400)
        else:
            raise RuntimeError("Dirty guard accepted pending keys")
        D1().query(f"UPDATE {TARGET} SET raw_json='wrong' WHERE ad_id='010'")
        try:
            D1().query(drain_sql())
        except Exception as exc:
            import urllib.error
            check(isinstance(exc,urllib.error.HTTPError) and exc.code==400)
        else:
            raise RuntimeError("Dirty mismatch accepted")
        check(D1().query(f"SELECT count(*) n FROM {DIRTY}")[0]["n"]==3)
        D1().query(f"UPDATE {TARGET} SET raw_json='dirty update' WHERE ad_id='010'")
        drain=D1()
        drain.query(drain_sql())
        D1().query(empty_guard_sql())
        print(json.dumps({"dirty_verified":True,"keys":3,"mutation_reads":mutation.reads,"mutation_writes":mutation.writes,"drain_reads":drain.reads,"drain_writes":drain.writes}))
        checkpoint_setup(D1())
        checkpoint_reset(D1())
        first=checkpoint_step(D1())
        check(first["checked"]==200 and not first["done"])
        D1().query(f"UPDATE {SOURCE} SET raw_json='checkpoint mutation' WHERE ad_id='001'")
        try:
            checkpoint_step(D1())
        except RuntimeError as exc:
            check(str(exc)=="Verification invalidated; reset required")
        else:
            raise RuntimeError("Stale checkpoint accepted")
        checkpoint_reset(D1())
        first=checkpoint_step(D1())
        second=checkpoint_step(D1())
        final=checkpoint_step(D1())
        check(first["checked"]==200 and second["checked"]==400 and final["done"] and final["checked"]==400)
        check(checkpoint_step(D1())==final)
        full=switch_sql()
        prefix="; ".join(guard(SOURCE,TARGET))+"; "
        check(full.startswith(prefix))
        # Reinstall dirty tracking atomically with online checkpoint.
        for table in (SOURCE,TARGET):
            for event in ("insert","update","delete"):
                D1().query(f"DROP TRIGGER {table}_dirty_{event}")
        D1().query(f"DROP TABLE {DIRTY}")
        D1().query(online_setup())
        D1().query(online_step())
        check(D1().query(f"SELECT cursor FROM {ONLINE_STATE}")[0]["cursor"] is not None)
        D1().query(f"UPDATE {SOURCE} SET raw_json='online mutation' WHERE ad_id='001'")
        D1().query(online_step())
        D1().query(online_step())
        check(D1().query(f"SELECT done FROM {ONLINE_STATE}")[0]["done"]==1)
        try:
            D1().query(online_cutover())
        except Exception as exc:
            import urllib.error
            check(isinstance(exc,urllib.error.HTTPError) and exc.code==400)
        else:
            raise RuntimeError("Online switch accepted dirty keys")
        D1().query(drain_sql())
        switch=D1()
        switch.query(online_cutover())
        print(json.dumps({"online_switch_verified":True,"reads":switch.reads,"writes":switch.writes}))
        print(json.dumps({"checkpoint_verified":True,"checked":final["checked"],"bounded_switch_reads":switch.reads,"bounded_switch_writes":switch.writes}))
        check(execute(D1(),"status")["phase"]=="switched")
        print(json.dumps({"atomic_epoch_switch_verified":True,"reads":switch.reads,"writes":switch.writes}))
        D1().query(f"UPDATE {SOURCE} SET raw_json='after' WHERE ad_id='001'")
        check(execute(D1(),"rollback")["phase"]=="copy")
        check(D1().query(f"SELECT raw_json FROM {SOURCE} WHERE ad_id='001'")[0]["raw_json"]=="after")
        print(json.dumps({"verified":True,"database":"test only"}))
    finally:
        for t in (SOURCE,TARGET,OLD,STATE,EPOCH,VERIFY_STATE,ONLINE_STATE,DIRTY,'repack_v2_online_batch','repack_v2_online_guard','repack_v2_dirty_batch','repack_v2_dirty_guard','repack_v2_epoch_guard'):
            D1().query(f"DROP TABLE IF EXISTS {t}")
        check(execute(D1(),"status")["phase"]=="empty")

if __name__=="__main__":
    main()
