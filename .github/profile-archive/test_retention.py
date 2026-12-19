import importlib.util,sqlite3,sys
spec=importlib.util.spec_from_file_location("retention_shadow",sys.argv[1])
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
for archive in (None,"compact_profile_lookup","compact_profile_blocks","compact_profile_buckets"):
    db=sqlite3.connect(":memory:")
    db.execute("CREATE TABLE kufar_profiles(profile_id TEXT PRIMARY KEY,source TEXT,first_seen TEXT)")
    db.execute("INSERT INTO kufar_profiles VALUES('account:sample','market_discovery','2026-01-01')")
    for t in module.REFERENCE_TABLES:db.execute("CREATE TABLE "+t+"(profile_id TEXT)")
    if archive:db.execute("CREATE TABLE "+archive+"(x INTEGER)")
    db.execute(module.orphan_sql(),("2026-12-19",10))
    assert db.execute("SELECT COUNT(*) FROM kufar_profiles").fetchone()[0]==int(archive is not None)
    db.close()
print("RETENTION_SHADOW_OK: legacy delete unchanged without archive; blocked with any archive table")
