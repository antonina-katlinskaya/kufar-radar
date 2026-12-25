"""Test-only online verification. Dirty tracking must be installed atomically with state."""
from bir_repack_rehearsal import SOURCE,TARGET,COLS
from bir_repack_dirty import setup_sql as dirty_setup,DIRTY,empty_guard_sql
from bir_repack_schema import guard,switch_sql
STATE="repack_v2_online_state"
def setup_sql():
    return dirty_setup()+f"CREATE TABLE {STATE}(id INTEGER PRIMARY KEY CHECK(id=1),cursor TEXT,done INTEGER NOT NULL CHECK(done IN (0,1))); INSERT INTO {STATE} VALUES(1,NULL,0);"
def step_sql():
    equal=" AND ".join("s."+c+" IS t."+c for c in COLS.split(","))
    return f"""CREATE TABLE repack_v2_online_batch(ad_id TEXT PRIMARY KEY NOT NULL);
    INSERT INTO repack_v2_online_batch
    SELECT ad_id FROM (
      SELECT ad_id FROM (SELECT ad_id FROM {SOURCE} WHERE ad_id>COALESCE((SELECT cursor FROM {STATE} WHERE id=1),'') ORDER BY ad_id LIMIT 200)
      UNION SELECT ad_id FROM (SELECT ad_id FROM {TARGET} WHERE ad_id>COALESCE((SELECT cursor FROM {STATE} WHERE id=1),'') ORDER BY ad_id LIMIT 200)
    ) ORDER BY ad_id LIMIT 200;
    CREATE TABLE repack_v2_online_guard(ok INTEGER CHECK(ok=1));
    INSERT INTO repack_v2_online_guard SELECT CASE WHEN EXISTS(
      SELECT 1 FROM repack_v2_online_batch k LEFT JOIN {SOURCE} s ON s.ad_id=k.ad_id
      LEFT JOIN {TARGET} t ON t.ad_id=k.ad_id WHERE NOT ({equal})
    ) THEN 0 ELSE 1 END;
    UPDATE {STATE} SET cursor=COALESCE((SELECT max(ad_id) FROM repack_v2_online_batch),cursor),
      done=CASE WHEN EXISTS(SELECT 1 FROM repack_v2_online_batch) THEN 0 ELSE 1 END WHERE id=1 AND done=0;
    DROP TABLE repack_v2_online_guard; DROP TABLE repack_v2_online_batch;"""
def cutover_sql():
    full=switch_sql()
    prefix="; ".join(guard(SOURCE,TARGET))+"; "
    if not full.startswith(prefix): raise RuntimeError("Unexpected switch SQL")
    return f"""CREATE TABLE repack_v2_online_guard(ok INTEGER CHECK(ok=1));
    INSERT INTO repack_v2_online_guard SELECT CASE WHEN EXISTS(SELECT 1 FROM {STATE} WHERE id=1 AND done=1)
      AND NOT EXISTS(SELECT 1 FROM {SOURCE} WHERE ad_id IS NULL OR ad_id='')
      AND NOT EXISTS(SELECT 1 FROM {TARGET} WHERE ad_id IS NULL OR ad_id='') THEN 1 ELSE 0 END;
    DROP TABLE repack_v2_online_guard;"""+empty_guard_sql()+full[len(prefix):]
