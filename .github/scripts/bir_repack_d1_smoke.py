"""Explicit test-only smoke test. Never touches production tables."""
from bir_repack_rehearsal import D1, SOURCE, TARGET, STATE
from bir_repack_schema import OLD
from bir_repack_controller import execute
import json

def check(condition):
    if not condition:
        raise RuntimeError("Smoke assertion failed")

def main():
    db=D1()
    check(execute(db,"status")["phase"]=="empty")
    try:
        check(execute(D1(),"setup")["phase"]=="copy")
        db=D1()
        db.query(f"INSERT INTO {SOURCE}(ad_id,profile_id,observed_at,raw_json,first_seen,last_seen) VALUES('001','p','t','raw','t','t')")
        db.query(f"DELETE FROM {TARGET}")
        check(execute(D1(),"copy")["more"])
        check(not execute(D1(),"copy")["more"])
        check(execute(D1(),"verify")["missing"]==0)
        check(execute(D1(),"switch")["phase"]=="switched")
        D1().query(f"UPDATE {SOURCE} SET raw_json='after'")
        check(execute(D1(),"rollback")["phase"]=="copy")
        check(D1().query(f"SELECT raw_json FROM {SOURCE}")[0]["raw_json"]=="after")
        print(json.dumps({"verified":True,"database":"test only"}))
    finally:
        for t in (SOURCE,TARGET,OLD,STATE):
            D1().query(f"DROP TABLE IF EXISTS {t}")
        check(execute(D1(),"status")["phase"]=="empty")

if __name__=="__main__":
    main()
