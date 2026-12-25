"""Test database only. No production deployment or destructive finalization."""
import argparse
import json
from bir_repack_rehearsal import D1, SOURCE, TARGET, STATE, copy_batch, compare
from bir_repack_schema import OLD, setup_sql, switch_sql, rollback_sql

def phase(db):
    names = {r["name"] for r in db.query("SELECT name FROM sqlite_schema WHERE type='table' AND name IN (?,?,?,?)",(SOURCE,TARGET,OLD,STATE))}
    if not names:
        return "empty"
    if names == {SOURCE,TARGET,STATE}:
        return "copy"
    if names == {SOURCE,OLD,STATE}:
        return "switched"
    raise RuntimeError("Unexpected rehearsal schema")

def execute(db, action):
    current = phase(db)
    if action == "status":
        return {"phase":current}
    if current != "empty" and action in ("copy","verify","switch","rollback"):
        # Rehearsal-only ceiling; production requires a different bounded verifier.
        for table in (SOURCE, OLD if current == "switched" else TARGET):
            rows = db.query(f"SELECT count(*) n FROM (SELECT ad_id FROM {table} LIMIT 401)")
            if rows[0]["n"] > 400:
                raise RuntimeError("Rehearsal row ceiling exceeded")
    if action == "setup" and current == "empty":
        db.query(setup_sql())
    elif action == "copy" and current == "copy":
        return {"more":copy_batch(db)}
    elif action == "verify" and current == "copy":
        return compare(db)
    elif action == "switch" and current == "copy":
        compare(db)
        db.query(switch_sql())
    elif action == "rollback" and current == "switched":
        db.query(rollback_sql())
    else:
        raise RuntimeError("Action not allowed in phase "+current)
    return {"phase":phase(db)}

def main():
    p=argparse.ArgumentParser()
    p.add_argument("action",choices=["status","setup","copy","verify","switch","rollback"])
    args=p.parse_args()
    db=D1()
    print(json.dumps({"result":execute(db,args.action),"reads":db.reads,"writes":db.writes}))

if __name__=="__main__":
    main()
