"""Bounded grouped archive transfer after the verified direct archive prefix.
Buckets are deterministic and complete; no per-profile lookup writes. Existing
direct blocks and hot profiles remain unchanged. Only isolated D1 is writable.
"""
import os,json,gzip,hashlib,tempfile,itertools,collections
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_profile_model as m
from bir_profile_archive_pilot import ARCHIVE_OBJECTS,verify_archive_inventory
from bir_profile_archive_batch import source_blocks,read_marks,pack_marks
from bir_profile_bucket_model import fingerprint,MAX_ROWS,KEY_BYTES

DDL=[
"CREATE TABLE compact_profile_buckets(bucket_id INTEGER NOT NULL,block_number INTEGER NOT NULL,membership BLOB NOT NULL,membership_sha256 TEXT NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,PRIMARY KEY(bucket_id,block_number)) WITHOUT ROWID",
"CREATE TABLE bir_compact_bucket_progress(bucket_id INTEGER PRIMARY KEY,source_sha256 TEXT NOT NULL,direct_count INTEGER NOT NULL,bucket_sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,block_count INTEGER NOT NULL,verified INTEGER NOT NULL CHECK(verified IN (0,1)))"
]
BUCKET_OBJECTS={("table",n,n) for n in ("compact_profile_buckets","bir_compact_bucket_progress")}
BUCKETS=4096

def verify_bucket_schema():
    expected={s.split("(")[0].split()[-1]:s for s in DDL}
    actual=b.query("SELECT name,sql FROM sqlite_schema WHERE name IN ('compact_profile_buckets','bir_compact_bucket_progress')")["results"]
    assert {r["name"]:r["sql"] for r in actual}==expected

def marks():
    rows=b.query("SELECT * FROM bir_compact_bucket_progress ORDER BY bucket_id")["results"]
    assert [r["bucket_id"] for r in rows]==list(range(len(rows))) and len(rows)<=BUCKETS
    assert all(r["source_sha256"]==b.SOURCE_HASH and r["verified"] in (0,1) and r["row_count"]>=0 and r["block_count"]>=0 for r in rows)
    # Pending extension buckets may be interleaved with verified buckets; callers resume every pending ID explicitly.
    return rows

def bucket_inventory(ledger,direct_count,require_verified=True):
    verify_bucket_schema()
    assert all(r["direct_count"]==direct_count and (r["verified"]==1 or not require_verified) for r in ledger)
    actual=b.query("SELECT bucket_id,COUNT(*) AS blocks,SUM(row_count) AS rows FROM compact_profile_buckets GROUP BY bucket_id ORDER BY bucket_id")["results"]
    assert actual==[{"bucket_id":r["bucket_id"],"blocks":r["block_count"],"rows":r["row_count"]} for r in ledger if r["block_count"]], "Grouped archive inventory mismatch"

def verify_bucket_inventory():
    direct_count=b.query("SELECT COUNT(*) AS n FROM compact_profile_lookup")["results"][0]["n"]
    bucket_inventory(marks(),direct_count)

def make_blocks(rows):
    result=[]
    for start in range(0,len(rows),MAX_ROWS):
        rs=rows[start:start+MAX_ROWS];payload,digest=m.pack(rs)
        member=b"".join(sorted(fingerprint(r[2])[1] for r in rs))
        result.append((start//MAX_ROWS,rs,member,b.sha(member),payload,digest))
    return result

def mark(bucket,blocks,direct_count,verified):
    digest=b.sha(json.dumps([[x[0],len(x[1]),x[3],x[5]] for x in blocks],separators=(",",":")).encode())
    return {"bucket_id":bucket,"source_sha256":b.SOURCE_HASH,"direct_count":direct_count,"bucket_sha256":digest,"row_count":sum(len(x[1]) for x in blocks),"block_count":len(blocks),"verified":verified}

def verify_block(bucket,block):
    number,rows,member,md,payload,digest=block
    found=b.query("SELECT block_number,hex(membership) AS member,membership_sha256,hex(payload) AS packed,sha256,row_count FROM compact_profile_buckets WHERE bucket_id=? AND block_number=?",(bucket,number))["results"]
    assert len(found)==1
    r=found[0];assert r["block_number"]==number and r["membership_sha256"]==md and r["sha256"]==digest and r["row_count"]==len(rows)
    assert bytes.fromhex(r["member"])==member and bytes.fromhex(r["packed"])==payload
    assert [tuple(x) for x in json.loads(gzip.decompress(bytes.fromhex(r["packed"]))) ]==rows
    assert all(fingerprint(r[2])[0]==bucket for r in rows)

def exclude_overlap(rows):
    for i in range(0,len(rows),40):
        part=rows[i:i+40];acc=[r[2] for r in part];ids=[r[1] for r in part];q=",".join("?" for _ in acc)
        assert not b.query("SELECT profile_id FROM kufar_profiles WHERE account_id IN ("+q+") OR profile_id IN ("+q+")",acc+ids)["results"]
        assert not b.query("SELECT account_id FROM compact_profile_lookup WHERE account_id IN ("+q+")",acc)["results"]

def report(x):
    print("BUCKET_BATCH_REPORT",json.dumps(x),flush=True)
    Path("profile-bucket-batch-report.json").write_text(json.dumps(x,indent=2))

def main():
    # A separately reviewed cap allows larger later runs, while keeping today's
    # pilot very small. Always query account quotas before any mutation.
    n=int(os.environ.get("BUCKET_BATCH_COUNT","8"));assert 1<=n<=512
    b.WRITE_BUDGET=max(200,n*4+50)
    b.READ_BUDGET=100000
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    target=b.api();assert target["uuid"]==b.TARGET and target["name"]==b.TARGET_NAME and target["file_size"]<450_000_000
    if not b.quota():report({"status":"quota_stop","production_writes":0});return
    direct=read_marks();assert direct and all(r["verified"]==1 for r in direct)
    direct_count=sum(r["row_count"] for r in direct)
    verify_archive_inventory()
    actual={(r["type"],r["name"],r["tbl_name"]) for r in b.query("SELECT type,name,tbl_name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV'")["results"]}
    has_bucket=BUCKET_OBJECTS<=actual
    assert has_bucket or not (BUCKET_OBJECTS&actual)
    old=marks() if has_bucket else []
    if has_bucket:bucket_inventory(old,direct_count,False)
    pending=[r["bucket_id"] for r in old if not r["verified"]]
    chosen=pending or list(range(len(old),min(len(old)+n,BUCKETS)))
    assert len(chosen)<=512
    if not chosen:
        verify_bucket_inventory();report({"status":"bucket_complete","direct_profiles":direct_count,"grouped_profiles":sum(r["row_count"] for r in old),"production_writes":0});return
    raw=Path("backup/bir-backup.enc").read_bytes();manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH==manifest["encrypted_backup_sha256"]
    assert manifest["backup_run_id"]==b.BACKUP_RUN and manifest["verified_local_replay"]
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        db=p.sqlite.connect(str(Path(tmp)/"source.sqlite"));db.executescript(dump.decode());del dump
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        _,_,_,objects,_=b.prepare(db,manifest);m.ref_inventory(db)
        fields,keys,fp,_=p.shape(db,m.TABLE)
        assert fields==["rowid","profile_id","account_id","company","contact_names","profile_url","source","enabled","first_seen","last_seen"]
        first=next(x for x in manifest["parts"] if x["stage"]=="data" and x["table"]=="kufar_profiles")
        prefix=list(itertools.islice(p.ordered(db,m.TABLE,fields,keys),first["rows"]));assert len(prefix)==1600
        cutoff=prefix[-1][0]
        for block,row in zip(source_blocks(db,fields,cutoff,len(direct)),direct):
            # Source hashes prove already archived prefix is exactly disjoint.
            assert pack_marks(block,1)==row
        pred=m.cold_predicate(True)+" AND account_id IS NOT NULL AND profile_id=('account:'||account_id) AND p.rowid>?"
        cur=db.execute("SELECT "+",".join("p."+p.q(x) for x in fields)+" FROM kufar_profiles p WHERE "+pred+" ORDER BY p.rowid",(cutoff,))
        skipped=sum(1 for _ in itertools.islice(cur,direct_count));assert skipped==direct_count
        groups=collections.defaultdict(list)
        for r in cur:groups[fingerprint(r[2])[0]].append(r)
        eligible=sum(map(len,groups.values()))
        for r in old:
            assert mark(r["bucket_id"],make_blocks(groups[r["bucket_id"]]),direct_count,r["verified"])==r
        prepared={i:make_blocks(groups[i]) for i in chosen}
        db.close()
    assert actual==(objects|ARCHIVE_OBJECTS|(BUCKET_OBJECTS if has_bucket else set()))
    assert b.query("SELECT COUNT(*) AS n,MAX(rowid) AS last FROM kufar_profiles")["results"]==[{"n":1600,"last":cutoff}]
    before=b.api()["file_size"];meta=None
    for blocks in prepared.values():
        for block in blocks:exclude_overlap(block[1])
    if not pending:
        lines=[] if has_bucket else list(DDL)
        for bucket,blocks in prepared.items():
            for number,rs,member,md,payload,digest in blocks:
                lines.append("INSERT INTO compact_profile_buckets VALUES("+",".join(map(p.literal,(bucket,number,member,md,payload,digest,len(rs))))+")")
            lines.append("INSERT INTO bir_compact_bucket_progress VALUES("+",".join(map(p.literal,mark(bucket,blocks,direct_count,0).values()))+")")
        assert all(len((s+";").encode())<=p.MAX_SQL_BYTES for s in lines)
        assert len(lines)+len(chosen)<=b.WRITE_BUDGET
        if not b.quota():report({"status":"quota_stop","production_writes":0});return
        print("BUCKET_BATCH_START",json.dumps({"buckets":[chosen[0],chosen[-1]],"profiles":sum(len(x[1]) for v in prepared.values() for x in v)}),flush=True)
        meta=b.import_native(b.sql_bytes(lines))
        print("BUCKET_BATCH_META",json.dumps({k:meta.get(k) for k in ("rows_read","rows_written","size_after","changes")}),flush=True)
        assert meta["rows_written"]+len(chosen)<=b.WRITE_BUDGET
        expected=old+[mark(i,prepared[i],direct_count,0) for i in chosen]
    else:expected=old
    assert marks()==expected
    bucket_inventory(expected,direct_count,False)
    for bucket,blocks in prepared.items():
        for block in blocks:verify_block(bucket,block)
        assert b.query("UPDATE bir_compact_bucket_progress SET verified=1 WHERE bucket_id=? AND verified=0",(bucket,))["meta"]["changes"]==1
    final=marks()
    assert final==[{**r,"verified":1} for r in expected]
    verify_bucket_inventory()
    report({"status":"verified_grouped_batch","buckets_total":len(final),"grouped_profiles":sum(r["row_count"] for r in final),"eligible_grouped_profiles":eligible,"direct_profiles":direct_count,"new_profiles":sum(mark(i,prepared[i],direct_count,0)["row_count"] for i in chosen) if not pending else 0,"candidate_before":before,"candidate_after":b.api()["file_size"],"native_import_meta":meta,"confirmation_writes":len(chosen),"production_writes":0})
if __name__=="__main__":main()
