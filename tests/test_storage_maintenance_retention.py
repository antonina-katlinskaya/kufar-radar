import sqlite3
from notifications.storage_maintenance import budget, orphan_sql, REFERENCE_TABLES

def test_budget_preserves_free_limits_and_reserve():
    assert budget({"reads": 1_010_797, "writes": 17_065},
                  {"reads": 4_422_275, "writes": 75_537}) == 10_000
    assert budget({"reads": 4_500_000, "writes": 17_065},
                  {"reads": 4_422_275, "writes": 75_537}) == 0
    assert budget({"reads": 1_010_797, "writes": 89_000},
                  {"reads": 4_422_275, "writes": 75_537}) == 999
    assert budget({"reads": 1_010_797, "writes": 90_000},
                  {"reads": 4_422_275, "writes": 75_537}) == 0

def test_cleanup_preserves_all_seven_reference_paths_and_recent_rows():
    db=sqlite3.connect(":memory:")
    db.execute("CREATE TABLE kufar_profiles(profile_id TEXT PRIMARY KEY,source TEXT,first_seen TEXT)")
    rows=[("old-a","market_discovery","2026-12-01"),
          ("old-b","market_discovery","2026-12-01"),
          ("new","market_discovery","2026-12-14"),
          ("verified","v7_census","2026-12-01"),
          ("unknown-date","market_discovery","invalid")]
    for i,t in enumerate(REFERENCE_TABLES):
        db.execute(f"CREATE TABLE {t}(profile_id TEXT)")
        key=f"linked-{i}"
        db.executemany(f"INSERT INTO {t} VALUES(?)",[(key,), (None,)])
        rows.append((key,"market_discovery","2026-12-01"))
    db.executemany("INSERT INTO kufar_profiles VALUES(?,?,?)", rows)
    assert db.execute(orphan_sql(),("2026-12-08",1)).rowcount==1
    assert db.execute(orphan_sql(),("2026-12-08",100)).rowcount==1
    assert db.execute(orphan_sql(),("2026-12-08",100)).rowcount==0
    assert {r[0] for r in db.execute("SELECT profile_id FROM kufar_profiles")} == (
        {"new","verified","unknown-date"} | {f"linked-{i}" for i in range(7)}
    )
