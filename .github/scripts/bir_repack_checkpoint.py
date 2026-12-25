"""Rehearsal only: persistent verification progress, invalidated by any mutation."""
from bir_repack_epoch import EPOCH,version,epoch_guard
from bir_repack_rehearsal import SOURCE,TARGET
from bir_repack_bounded_verify import verify_page
STATE="repack_v2_verify_state"
def setup(db):
    db.query(f"CREATE TABLE {STATE}(id INTEGER PRIMARY KEY CHECK(id=1),epoch INTEGER NOT NULL,cursor TEXT,checked INTEGER NOT NULL,done INTEGER NOT NULL)")
def reset(db):
    for table in (SOURCE,TARGET):
        if db.query(f"SELECT ad_id FROM {table} WHERE ad_id IS NULL LIMIT 1"):
            raise RuntimeError("NULL primary key")
    db.query(f"INSERT OR REPLACE INTO {STATE} SELECT 1,version,NULL,0,0 FROM {EPOCH} WHERE id=1")
def step(db):
    s=db.query(f"SELECT * FROM {STATE} WHERE id=1")[0]
    if version(db)!=s["epoch"]: raise RuntimeError("Verification invalidated; reset required")
    if s["done"]: return s
    p=verify_page(db,s["cursor"])
    # CAS prevents concurrent verifiers from advancing the same checkpoint twice.
    db.query(f"""UPDATE {STATE} SET cursor=?,checked=checked+?,done=?
        WHERE id=1 AND epoch=? AND cursor IS ? AND checked=? AND done=0
        AND EXISTS(SELECT 1 FROM {EPOCH} WHERE id=1 AND version=?)""",
        (p["cursor"],p["checked"],int(p["done"]),s["epoch"],s["cursor"],s["checked"],s["epoch"]))
    result=db.query(f"SELECT * FROM {STATE} WHERE id=1")[0]
    if version(db)!=s["epoch"]: raise RuntimeError("Verification invalidated; reset required")
    return result
