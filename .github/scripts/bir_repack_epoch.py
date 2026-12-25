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
    return f"CREATE TABLE repack_v2_epoch_guard(ok INTEGER CHECK(ok=1)); INSERT INTO repack_v2_epoch_guard SELECT CASE WHEN version={expected} THEN 1 ELSE 0 END FROM {EPOCH} WHERE id=1; DROP TABLE repack_v2_epoch_guard;"
