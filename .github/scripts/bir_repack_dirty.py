"""Rehearsal only. Track every changed key on both sides during baseline scan."""
from bir_repack_rehearsal import SOURCE,TARGET,COLS
DIRTY="repack_v2_dirty"
def setup_sql():
    statements=[f"CREATE TABLE {DIRTY}(ad_id TEXT PRIMARY KEY NOT NULL)"]
    for table in (SOURCE,TARGET):
        for event,refs in (("INSERT",("NEW",)),("UPDATE",("OLD","NEW")),("DELETE",("OLD",))):
            body=" ".join(f"INSERT INTO {DIRTY}(ad_id) VALUES({ref}.ad_id) ON CONFLICT(ad_id) DO NOTHING;" for ref in refs)
            statements.append(f"CREATE TRIGGER {table}_dirty_{event.lower()} AFTER {event} ON {table} BEGIN {body} END")
    return "; ".join(statements)+";"
def drain_sql(limit=200):
    if type(limit) is not int or not 1<=limit<=200: raise ValueError("Invalid limit")
    equal=" AND ".join("s."+c+" IS t."+c for c in COLS.split(","))
    return f"""CREATE TABLE repack_v2_dirty_batch(ad_id TEXT PRIMARY KEY NOT NULL);
    INSERT INTO repack_v2_dirty_batch SELECT ad_id FROM {DIRTY} ORDER BY ad_id LIMIT {limit};
    CREATE TABLE repack_v2_dirty_guard(ok INTEGER CHECK(ok=1));
    INSERT INTO repack_v2_dirty_guard SELECT CASE WHEN EXISTS(
      SELECT 1 FROM repack_v2_dirty_batch k LEFT JOIN {SOURCE} s ON s.ad_id=k.ad_id
      LEFT JOIN {TARGET} t ON t.ad_id=k.ad_id WHERE NOT ({equal})
    ) THEN 0 ELSE 1 END;
    DELETE FROM {DIRTY} WHERE ad_id IN (SELECT ad_id FROM repack_v2_dirty_batch);
    DROP TABLE repack_v2_dirty_guard; DROP TABLE repack_v2_dirty_batch;"""
def empty_guard_sql():
    return f"""CREATE TABLE repack_v2_dirty_guard(ok INTEGER CHECK(ok=1));
    INSERT INTO repack_v2_dirty_guard SELECT CASE WHEN EXISTS(SELECT 1 FROM {DIRTY}) THEN 0 ELSE 1 END;
    DROP TABLE repack_v2_dirty_guard;"""
