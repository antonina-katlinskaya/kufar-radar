"""Offline-only delta inventory between two independently verified Bir exports."""
import gzip,hashlib,json,os,tempfile
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_plan as p
import bir_compact_copy_bootstrap as b
import bir_compact_profile_model as m

OLD_SHA=b.SOURCE_HASH
NEW_SHA="e57d891921724805cb0d13917fecbd547d86886ae25477401d39d9459cc08200"

def restore(encrypted,path,expected):
    blob=Path(encrypted).read_bytes()
    assert blob[:4]==b"BIR1" and hashlib.sha256(blob).hexdigest()==expected
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=blob[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    raw=gzip.decompress(AESGCM(key).decrypt(blob[20:32],blob[32:],b"bir-backup-v1"))
    db=p.sqlite.connect(str(path))
    db.executescript(raw.decode());del raw
    assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
    return db

def table_diff(db,latest,t):
    q=p.q;name=q(t)
    a=list(db.execute("PRAGMA main.table_xinfo("+name+")"))
    z=list(latest.execute("PRAGMA table_xinfo("+name+")"))
    if a!=z:return {"table":t,"schema_changed":True}
    cols=[r[1] for r in a]
    keys=[r[1] for r in sorted((r for r in a if r[5]),key=lambda r:r[5])]
    has_rowid=p.shape(db,t)[1]==["rowid"]
    if not keys:keys=["rowid"]
    # Explicit logical primary key, except for tables with only rowid identity.
    for side in ("main","fresh"):
        assert db.execute("SELECT COUNT(*) FROM "+side+"."+name+" WHERE "+" OR ".join(q(k)+" IS NULL" for k in keys)).fetchone()[0]==0
    join=" AND ".join("o."+q(k)+" IS n."+q(k) for k in keys)
    compared=" OR ".join("(o."+q(c)+" IS NOT n."+q(c)+" OR typeof(o."+q(c)+")<>typeof(n."+q(c)+"))" for c in cols)
    old_count=db.execute("SELECT COUNT(*) FROM main."+name).fetchone()[0]
    new_count=db.execute("SELECT COUNT(*) FROM fresh."+name).fetchone()[0]
    both=db.execute("SELECT COUNT(*) FROM main."+name+" o JOIN fresh."+name+" n ON "+join).fetchone()[0]
    changed=db.execute("SELECT COUNT(*) FROM main."+name+" o JOIN fresh."+name+" n ON "+join+" WHERE "+compared).fetchone()[0]
    moved=db.execute("SELECT COUNT(*) FROM main."+name+" o JOIN fresh."+name+" n ON "+join+" WHERE o.rowid IS NOT n.rowid").fetchone()[0] if has_rowid else 0
    return {"table":t,"keys":keys,"old_rows":old_count,"new_rows":new_count,"inserted":new_count-both,"missing_in_new":old_count-both,"changed":changed,"rowid_moved":moved}

def archive_impact(db):
    m.ref_inventory(db)
    cutoff=db.execute("SELECT rowid FROM kufar_profiles ORDER BY rowid LIMIT 1 OFFSET 1599").fetchone()[0]
    db.execute("CREATE TEMP TABLE delta_archived_profiles(profile_id TEXT PRIMARY KEY,account_id TEXT) WITHOUT ROWID")
    db.execute("INSERT INTO delta_archived_profiles SELECT p.profile_id,p.account_id FROM kufar_profiles p WHERE p.rowid>? AND "+m.cold_predicate(False)+" AND account_id IS NOT NULL AND COALESCE(profile_id=('account:'||account_id),0)",(cutoff,))
    assert db.execute("SELECT COUNT(*) FROM delta_archived_profiles").fetchone()[0]==240622
    cutoff=db.execute("SELECT rowid FROM kufar_ads_live ORDER BY rowid LIMIT 1 OFFSET 23999").fetchone()[0]
    db.execute("CREATE TEMP TABLE delta_archived_ads(ad_id TEXT PRIMARY KEY) WITHOUT ROWID")
    db.execute("INSERT INTO delta_archived_ads SELECT ad_id FROM kufar_ads_live WHERE rowid>? AND present=0",(cutoff,))
    assert db.execute("SELECT COUNT(*) FROM delta_archived_ads").fetchone()[0]==12519
    db.execute("CREATE TEMP TABLE delta_referenced(profile_id TEXT PRIMARY KEY) WITHOUT ROWID")
    for t in sorted(m.EXPECTED_REFS):
        db.execute("INSERT OR IGNORE INTO delta_referenced SELECT a.profile_id FROM fresh."+p.q(t)+" r JOIN delta_archived_profiles a ON a.profile_id=r.profile_id")
    db.execute("INSERT OR IGNORE INTO delta_referenced SELECT a.profile_id FROM fresh.kufar_ads_live r JOIN delta_archived_profiles a ON a.account_id=CAST(json_extract(r.raw_json,'$.account_id') AS TEXT) WHERE json_valid(r.raw_json)")
    def count(query):return db.execute(query).fetchone()[0]
    def changed(t,key,archive):
        fields=[r[1] for r in db.execute("PRAGMA main.table_info("+p.q(t)+")")]
        cond=" OR ".join("o."+p.q(c)+" IS NOT n."+p.q(c) for c in fields)
        return count("SELECT COUNT(*) FROM main."+p.q(t)+" o JOIN fresh."+p.q(t)+" n USING("+p.q(key)+") JOIN "+archive+" a USING("+p.q(key)+") WHERE "+cond)
    return {"archived_profiles_now_referenced":count("SELECT COUNT(*) FROM delta_referenced"),
            "archived_profiles_changed":changed("kufar_profiles","profile_id","delta_archived_profiles"),
            "archived_profiles_missing_in_new":count("SELECT COUNT(*) FROM delta_archived_profiles a LEFT JOIN fresh.kufar_profiles n USING(profile_id) WHERE n.profile_id IS NULL"),
            "archived_ads_now_active":count("SELECT COUNT(*) FROM delta_archived_ads a JOIN fresh.kufar_ads_live n USING(ad_id) WHERE n.present=1"),
            "archived_ads_changed":changed("kufar_ads_live","ad_id","delta_archived_ads"),
            "archived_ads_missing_in_new":count("SELECT COUNT(*) FROM delta_archived_ads a LEFT JOIN fresh.kufar_ads_live n USING(ad_id) WHERE n.ad_id IS NULL")}

def main():
    assert os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    with tempfile.TemporaryDirectory() as d:
        old=restore("old/bir-backup.enc",Path(d)/"old.sqlite",OLD_SHA)
        fresh=restore("fresh/bir-backup.enc",Path(d)/"fresh.sqlite",NEW_SHA)
        old.execute("ATTACH DATABASE ? AS fresh",(str(Path(d)/"fresh.sqlite"),))
        s1={(typ,name):ddl for typ,name,_,ddl in p.schema(old)}
        s2={(typ,name):ddl for typ,name,_,ddl in p.schema(fresh)}
        changes=[{"type":typ,"name":name,"change":"added" if (typ,name) not in s1 else "removed" if (typ,name) not in s2 else "changed"} for typ,name in sorted(set(s1)|set(s2)) if s1.get((typ,name))!=s2.get((typ,name))]
        tables=sorted(n for typ,n in set(s1)&set(s2) if typ=="table")
        rows=[table_diff(old,fresh,t) for t in tables]
        report={"status":"verified_readonly_delta_plan","old_backup_run":50226566119,"latest_verified_backup_run":50986594555,"latest_audit_run":50988169042,"schema_changes":changes,"tables":rows,"archive_impact":archive_impact(old),"source_writes":0,"candidate_writes":0,"cutover":"not_performed"}
        Path("bir-delta-plan.json").write_text(json.dumps(report,indent=2))
        print("BIR_DELTA_PLAN",json.dumps(report),flush=True)
        old.close();fresh.close()
if __name__=="__main__":main()
