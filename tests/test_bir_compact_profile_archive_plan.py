import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/".github"/"scripts"))
import bir_compact_copy_continue as cc
import bir_compact_copy_plan as p
import bir_compact_profile_model as model
from bir_profile_archive_batch import source_blocks,pack_marks
from bir_profile_bucket_batch import make_blocks,mark,BUCKETS
from bir_profile_bucket_model import fingerprint

def add_profile(db,profile,account,source,first,last):
    db.execute(
      "INSERT INTO kufar_profiles(profile_id,account_id,company,contact_names,profile_url,source,enabled,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?,?)",
      (profile,account,"Company","Contact",None,source,1,first,last)
    )

def test_profile_plan_extends_old_bucket_blocks_and_keeps_only_referenced_profiles_hot():
    db=p.sqlite.connect(":memory:")
    db.execute("""CREATE TABLE kufar_profiles(
      profile_id TEXT PRIMARY KEY,account_id TEXT UNIQUE,company TEXT,contact_names TEXT,
      profile_url TEXT,source TEXT NOT NULL,enabled INTEGER NOT NULL DEFAULT 1,
      first_seen TEXT NOT NULL,last_seen TEXT)""")
    for table in ("kufar_ads_live","kufar_bridge_seen_state","kufar_bridge_state",
                  "kufar_employee_profile_map","kufar_import_scans",
                  "kufar_profile_cycle_seen","kufar_reference_snapshot"):
        if table=="kufar_ads_live":
            db.execute("CREATE TABLE kufar_ads_live(ad_id TEXT,profile_id TEXT,raw_json TEXT)")
        else:
            db.execute("CREATE TABLE "+table+"(profile_id TEXT)")
    # The first 1,600 rows are the already-loaded bootstrap prefix.
    for i in range(1600):
        add_profile(db,f"account:prefix-{i}",f"prefix-{i}","market_discovery","2026-09-01","2026-09-01")
    # One profile is referenced by an ad profile_id, another only by raw_json.account_id.
    add_profile(db,"account:referenced","referenced","market_discovery","2026-09-01","2026-09-01")
    add_profile(db,"account:json-ref","json-ref","market_discovery","2026-09-01","2026-09-01")
    db.execute("INSERT INTO kufar_ads_live VALUES('ad-ref','account:referenced','{}')")
    db.execute("INSERT INTO kufar_ads_live VALUES('ad-json','account:other','{\"account_id\":\"json-ref\"}')")
    # Old unreferenced rows: one direct block and four grouped rows.
    for i in range(128):
        add_profile(db,f"account:direct-{i}",f"direct-{i}","market_discovery","2026-09-01","2026-09-01")
    for i in range(4):
        add_profile(db,f"account:old-{i}",f"old-{i}","market_discovery","2026-09-01","2026-09-01")
    # Newer but still unreferenced rows must also be appended to buckets.
    for i in range(3):
        add_profile(db,f"account:new-{i}",f"new-{i}","market_discovery","2026-12-01","2026-12-01")
    model.ref_inventory(db)
    fields,keys,fp,nidx=p.shape(db,"kufar_profiles")
    prefix=list(__import__("itertools").islice(p.ordered(db,"kufar_profiles",fields,keys),1600))
    first=cc.make_part(1,"kufar_profiles",fields,prefix,nidx)
    manifest={"parts":[{"part":1,"stage":"data","table":"kufar_profiles","rows":1600,"sha256":first["sha256"]}]}
    direct=list(source_blocks(db,fields,prefix[-1][0],1))
    assert len(direct)==1 and len(direct[0][1])==128
    direct_marks=[pack_marks(direct[0],1)]
    old_pred=model.cold_predicate(True)+" AND account_id IS NOT NULL AND COALESCE(profile_id=('account:'||account_id),0)"
    cols=",".join("p."+p.q(x) for x in fields)
    cutoff=prefix[-1][0]
    old_rows=list(db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE ("+old_pred+") AND p.rowid>? ORDER BY p.rowid",(cutoff,)))
    old_groups={}
    import collections
    old_groups=collections.defaultdict(list)
    for row in old_rows[128:]:
        old_groups[fingerprint(row[2])[0]].append(row)
    old_blocks={i:make_blocks(old_groups[i]) for i in range(BUCKETS)}
    all_pred=model.cold_predicate(False)+" AND account_id IS NOT NULL AND COALESCE(profile_id=('account:'||account_id),0)"
    all_rows=list(db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE ("+all_pred+") AND p.rowid>? ORDER BY p.rowid",(cutoff,)))
    old_ids={r[1] for r in old_rows}
    extras=[r for r in all_rows if r[1] not in old_ids]
    extra_groups=collections.defaultdict(list)
    for row in extras:extra_groups[fingerprint(row[2])[0]].append(row)
    grouped=[]
    for i in range(BUCKETS):
        appended=[]
        for number,block in enumerate(make_blocks(extra_groups[i]),start=len(old_blocks[i])):
            appended.append((number,*block[1:]))
        grouped.append(mark(i,old_blocks[i]+appended,128,1))
    db.execute("DROP TABLE referenced_profiles")
    parts,batches,archived=cc.profile_plan(db,manifest,direct_marks,grouped)
    assert archived==len(all_rows)==135
    assert sum(x["rows"] for x in parts)+archived==db.execute("SELECT COUNT(*) FROM kufar_profiles").fetchone()[0]
    assert sum(x["rows"] for x in parts)==1602
    assert batches[1]==prefix
    suffix=[r for part in parts[1:] for r in batches[part["part"]]]
    assert {r[1] for r in suffix}=={"account:referenced","account:json-ref"}
    assert all(r[1] not in {x[1] for x in all_rows} for r in suffix)
    db.close()
