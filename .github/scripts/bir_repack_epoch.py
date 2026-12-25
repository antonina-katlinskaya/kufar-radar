"""Test-only mutation epoch; any intervening change invalidates a verification pass."""
from bir_repack_rehearsal import SOURCE,TARGET
EPOCH="repack_v2_epoch"
def setup_epoch():
    statements=[f"CREATE TABLE {EPOCH}(id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL)",f"INSERT INTO {EPOCH} VALUES(1,0)"]
    for table in (SOURCE,TARGET):
        for event in ("INSERT","UPDATE","DELETE"):
            statements.append(f"CREATE TRIGGER {table}_epoch_{event.lower()} AFTER {event} ON {table} BEGIN UPDATE {EPOCH} SET version=version+1 WHERE id=1; END")
    return "; ".join(statements)+";"
def version(db):
    return db.query(f"SELECT version FROM {EPOCH} WHERE id=1")[0]["version"]
def epoch_guard(expected):
    if type(expected) is not int or expected<0: raise ValueError("Invalid epoch")
    return f"CREATE TABLE repack_v2_epoch_guard(ok INTEGER CHECK(ok=1)); INSERT INTO repack_v2_epoch_guard SELECT CASE WHEN EXISTS(SELECT 1 FROM {EPOCH} WHERE id=1 AND version={expected}) THEN 1 ELSE 0 END; DROP TABLE repack_v2_epoch_guard;"

def verified_epoch(db):
    from bir_repack_bounded_verify import verify_page
    start=version(db)
    for table in (SOURCE,TARGET):
        if db.query(f"SELECT ad_id FROM {table} WHERE ad_id IS NULL LIMIT 1"):
            raise RuntimeError("NULL primary key")
    cursor=None
    checked=0
    while True:
        page=verify_page(db,cursor)
        checked+=page["checked"]
        if page["done"]: break
        cursor=page["cursor"]
    if version(db)!=start: raise RuntimeError("Verification invalidated")
    return start,checked
