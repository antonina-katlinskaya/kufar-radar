"""SQL builders for isolated repack rehearsal; no automatic execution."""
from bir_repack_rehearsal import COLS, SOURCE, TARGET, STATE
OLD = "repack_v2_old"
FIELDS = COLS.split(",")

def ddl(t):
    return f"""CREATE TABLE {t}(ad_id TEXT PRIMARY KEY,profile_id TEXT NOT NULL,observed_at TEXT NOT NULL,list_time TEXT,price_eur REAL,price_byn REAL,area REAL,rooms INTEGER,floor INTEGER,address TEXT,title TEXT,url TEXT,raw_json TEXT NOT NULL,first_seen TEXT NOT NULL,last_seen TEXT NOT NULL,present INTEGER NOT NULL DEFAULT 1)"""

def indexes(t):
    return [f"CREATE INDEX {t}_p ON {t}(profile_id,present)",f"CREATE INDEX {t}_o ON {t}(present,observed_at)"]

def fx(t,name):
    fields = "present price_eur area rooms floor address title url profile_id list_time".split()
    condition = " AND ".join(f"OLD.{c} IS NEW.{c}" for c in fields)
    return f"CREATE TRIGGER {name} BEFORE UPDATE ON {t} WHEN {condition} AND OLD.price_byn IS NOT NEW.price_byn BEGIN SELECT RAISE(IGNORE); END"

def sync(a,b,k):
    values = ",".join("NEW."+c for c in FIELDS)
    return [
        f"CREATE TRIGGER {k}_i AFTER INSERT ON {a} BEGIN INSERT OR REPLACE INTO {b} ({COLS}) VALUES({values}); END",
        f"CREATE TRIGGER {k}_u AFTER UPDATE ON {a} BEGIN DELETE FROM {b} WHERE ad_id=OLD.ad_id; INSERT OR REPLACE INTO {b} ({COLS}) VALUES({values}); END",
        f"CREATE TRIGGER {k}_d AFTER DELETE ON {a} BEGIN DELETE FROM {b} WHERE ad_id=OLD.ad_id; END",
    ]

def unsync(k):
    return [f"DROP TRIGGER {k}_{suffix}" for suffix in "iud"]

def guard(a,b):
    # CHECK failure aborts the entire multi-statement request.
    return [
        "CREATE TABLE repack_v2_guard(ok INTEGER CHECK(ok=1))",
        f"INSERT INTO repack_v2_guard SELECT CASE WHEN NOT EXISTS(SELECT {COLS} FROM {a} EXCEPT SELECT {COLS} FROM {b}) AND NOT EXISTS(SELECT {COLS} FROM {b} EXCEPT SELECT {COLS} FROM {a}) THEN 1 ELSE 0 END",
        "DROP TABLE repack_v2_guard",
    ]

def setup_sql():
    return "; ".join([ddl(SOURCE),*indexes(SOURCE),fx(SOURCE,"repack_v2_original_fx"),ddl(TARGET),*indexes(TARGET),f"CREATE TABLE {STATE}(id INTEGER PRIMARY KEY,cursor TEXT NOT NULL)",f"INSERT INTO {STATE} VALUES(1,'')",*sync(SOURCE,TARGET,"repack_v2_fwd")])+";"

def switch_sql():
    return "; ".join([*guard(SOURCE,TARGET),*unsync("repack_v2_fwd"),f"ALTER TABLE {SOURCE} RENAME TO {OLD}",f"ALTER TABLE {TARGET} RENAME TO {SOURCE}",fx(SOURCE,"repack_v2_new_fx"),*sync(SOURCE,OLD,"repack_v2_rev")])+";"

def rollback_sql():
    return "; ".join([*guard(SOURCE,OLD),*unsync("repack_v2_rev"),f"ALTER TABLE {SOURCE} RENAME TO {TARGET}",f"ALTER TABLE {OLD} RENAME TO {SOURCE}", "DROP TRIGGER repack_v2_new_fx", *sync(SOURCE,TARGET,"repack_v2_fwd")])+";"
