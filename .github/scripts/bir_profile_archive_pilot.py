"""One actual 128-profile archive block in the isolated compact D1 only.
No original profiles or ads are deleted. No bridge is deployed or rebound.
"""
import os,json,gzip,hashlib,tempfile,itertools
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
import bir_compact_profile_model as m
import bir_compact_copy_plan as p

b.WRITE_BUDGET=500
b.READ_BUDGET=10000
DDLS=[
"CREATE TABLE compact_profile_blocks(block_id INTEGER PRIMARY KEY,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL)",
"CREATE TABLE compact_profile_lookup(account_id TEXT PRIMARY KEY NOT NULL,block_id INTEGER NOT NULL,slot INTEGER NOT NULL) WITHOUT ROWID",
"CREATE TABLE bir_compact_profile_progress(block_id INTEGER PRIMARY KEY,source_sha256 TEXT NOT NULL,payload_sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,verified INTEGER NOT NULL CHECK(verified IN (0,1)))",
]
ARCHIVE_OBJECTS={("table",n,n) for n in ("compact_profile_blocks","compact_profile_lookup","bir_compact_profile_progress")}

def verify_archive_schema():
    actual=b.query("SELECT name,sql FROM sqlite_schema WHERE name IN ('compact_profile_blocks','compact_profile_lookup','bir_compact_profile_progress')")["results"]
    expected={s.split("(")[0].split()[-1]:s for s in DDLS}
    assert {r["name"]:r["sql"] for r in actual}==expected

def verify_archive_inventory():
    verify_archive_schema()
    r=b.query("SELECT (SELECT COUNT(*) FROM compact_profile_blocks) AS blocks,(SELECT COUNT(*) FROM bir_compact_profile_progress) AS marks,(SELECT COUNT(*) FROM bir_compact_profile_progress WHERE verified<>1 OR source_sha256<>?) AS unverified,(SELECT COALESCE(SUM(row_count),0) FROM bir_compact_profile_progress) AS expected,(SELECT COUNT(*) FROM compact_profile_lookup) AS actual",(b.SOURCE_HASH,))["results"][0]
    assert r["blocks"]==r["marks"] and r["unverified"]==0 and r["expected"]==r["actual"],"Archive progress is not fully confirmed"

def report(x):
    print("ARCHIVE_PILOT_REPORT",json.dumps(x),flush=True)
    Path("profile-archive-pilot-report.json").write_text(json.dumps(x,indent=2))

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    target=b.api();assert target["name"]==b.TARGET_NAME and target["uuid"]==b.TARGET
    if not b.quota():
        report({"status":"quota_stop","production_writes":0});return
    raw=Path("backup/bir-backup.enc").read_bytes();manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH==manifest["encrypted_backup_sha256"]
    assert manifest["backup_run_id"]==b.BACKUP_RUN and manifest["verified_local_replay"]
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        db=p.sqlite.connect(str(Path(tmp)/"source.sqlite"));db.executescript(dump.decode());del dump
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        _,_,_,objects,_=b.prepare(db,manifest)
        m.ref_inventory(db)
        fields,keys,fp,_=p.shape(db,m.TABLE)
        assert fields==["rowid","profile_id","account_id","company","contact_names","profile_url","source","enabled","first_seen","last_seen"]
        first=next(x for x in manifest["parts"] if x["stage"]=="data" and x["table"]=="kufar_profiles")
        prefix=list(itertools.islice(p.ordered(db,m.TABLE,fields,keys),first["rows"]))
        assert len(prefix)==1600
        cutoff=prefix[-1][0]
        pred=m.cold_predicate(True)+" AND account_id IS NOT NULL AND profile_id=('account:'||account_id) AND p.rowid>?"
        rows=list(db.execute("SELECT "+",".join("p."+p.q(x) for x in fields)+" FROM kufar_profiles p WHERE "+pred+" ORDER BY p.rowid LIMIT 128",(cutoff,)))
        assert len(rows)==128
        payload,digest=m.pack(rows)
        db.close()
    actual={(r["type"],r["name"],r["tbl_name"]) for r in b.query("SELECT type,name,tbl_name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV'")["results"]}
    assert actual in (objects,objects|ARCHIVE_OBJECTS)
    ledger=b.query("SELECT part_id,loaded_rows,total_rows,prefix_sha256,part_sha256,source_sha256 FROM bir_compact_copy_progress WHERE table_name='kufar_profiles'")["results"]
    assert len(ledger)==1
    l=ledger[0]
    assert l["part_id"]==first["part"] and l["loaded_rows"]==l["total_rows"]==1600 and l["prefix_sha256"]==l["part_sha256"]==first["sha256"] and l["source_sha256"]==b.SOURCE_HASH
    info=b.query("SELECT COUNT(*) AS n,MAX(rowid) AS last FROM kufar_profiles")["results"]
    assert info==[{"n":1600,"last":cutoff}]
    # Independently exclude any duplicate hot identity or account.
    for i in range(0,len(rows),40):
        accounts=[r[2] for r in rows[i:i+40]];ids=[r[1] for r in rows[i:i+40]];marks=",".join("?" for _ in accounts)
        assert not b.query("SELECT profile_id FROM kufar_profiles WHERE account_id IN ("+marks+") OR profile_id IN ("+marks+")",accounts+ids)["results"]
    before=b.api()["file_size"];meta=None
    if actual==objects:
        if not b.quota():
            report({"status":"quota_stop","production_writes":0});return
        statements=DDLS+["INSERT INTO compact_profile_blocks VALUES("+",".join(map(p.literal,(1,payload,digest,len(rows))))+")"]
        statements += ["INSERT INTO compact_profile_lookup VALUES("+",".join(map(p.literal,(r[2],1,slot)))+")" for slot,r in enumerate(rows)]
        statements += ["INSERT INTO bir_compact_profile_progress VALUES("+",".join(map(p.literal,(1,b.SOURCE_HASH,digest,len(rows),0)))+")"]
        assert all(len((s+";").encode())<=p.MAX_SQL_BYTES for s in statements)
        meta=b.import_native(b.sql_bytes(statements))
        print("ARCHIVE_PILOT_META",json.dumps({k:meta.get(k) for k in ("rows_read","rows_written","size_after","changes")}),flush=True)
        assert meta["rows_written"]+1<=b.WRITE_BUDGET
    verify_archive_schema()
    remote=b.query("SELECT block_id,hex(payload) AS packed,sha256,row_count FROM compact_profile_blocks")["results"]
    assert len(remote)==1 and remote[0]["block_id"]==1 and remote[0]["sha256"]==digest and remote[0]["row_count"]==len(rows)
    assert bytes.fromhex(remote[0]["packed"])==payload
    assert [tuple(r) for r in json.loads(gzip.decompress(bytes.fromhex(remote[0]["packed"]))) ]==rows
    lookup=b.query("SELECT account_id,block_id,slot FROM compact_profile_lookup ORDER BY slot")["results"]
    assert [(r["account_id"],r["block_id"],r["slot"]) for r in lookup]==[(r[2],1,i) for i,r in enumerate(rows)]
    marks=b.query("SELECT * FROM bir_compact_profile_progress")["results"]
    assert len(marks)==1
    mark=marks[0];assert mark["block_id"]==1 and mark["source_sha256"]==b.SOURCE_HASH and mark["payload_sha256"]==digest and mark["row_count"]==128 and mark["verified"] in (0,1)
    if mark["verified"]==0:
        assert b.query("UPDATE bir_compact_profile_progress SET verified=1 WHERE block_id=1 AND verified=0")["meta"]["changes"]==1
    verify_archive_inventory()
    report({"status":"verified_archive_block","archived_profiles":128,"compressed_blob_bytes":len(payload),"candidate_before":before,"candidate_after":b.api()["file_size"],"native_import_meta":meta,"original_profiles_deleted":0,"production_writes":0})

if __name__=="__main__":main()
