"""Explicit test-only smoke test. Never touches production tables."""
from bir_repack_rehearsal import D1, SOURCE, TARGET, STATE
from bir_repack_schema import OLD,switch_sql
from bir_repack_controller import execute
import json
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
        fresh_epoch=version(D1())
        cursor=None
        checked=0
        while True:
            page=verify_page(D1(),cursor)
            checked+=page["checked"]
            if page["done"]: break
            cursor=page["cursor"]
        check(checked==400)
        switch=D1()
        switch.query(epoch_guard(fresh_epoch)+switch_sql())
        check(execute(D1(),"status")["phase"]=="switched")
        print(json.dumps({"atomic_epoch_switch_verified":True,"reads":switch.reads,"writes":switch.writes}))
        D1().query(f"UPDATE {SOURCE} SET raw_json='after' WHERE ad_id='001'")
        check(execute(D1(),"rollback")["phase"]=="copy")
        check(D1().query(f"SELECT raw_json FROM {SOURCE} WHERE ad_id='001'")[0]["raw_json"]=="after")
        print(json.dumps({"verified":True,"database":"test only"}))
    finally:
        for t in (SOURCE,TARGET,OLD,STATE,EPOCH,'repack_v2_epoch_guard'):
            D1().query(f"DROP TABLE IF EXISTS {t}")
        check(execute(D1(),"status")["phase"]=="empty")

if __name__=="__main__":
    main()
