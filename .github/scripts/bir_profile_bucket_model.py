"""Offline alternative: hash-bucket membership index, one row per packed block.
Exact identity is checked in decompressed data; a fingerprint is only a filter.
No D1 requests, no deployed changes. Existing pilot archive is untouched.
"""
import gzip,hashlib,json,os,tempfile,time,collections,itertools
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_profile_model as m

BUCKET_BITS=12
MAX_ROWS=128
KEY_BYTES=8
DDL="CREATE TABLE compact_profile_buckets(bucket_id INTEGER NOT NULL,block_number INTEGER NOT NULL,membership BLOB NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,PRIMARY KEY(bucket_id,block_number)) WITHOUT ROWID"

def fingerprint(account):
    h=hashlib.sha256(account.encode()).digest()
    return int.from_bytes(h[:2],"big")>>(16-BUCKET_BITS),h[:KEY_BYTES]

def memberships(blob):
    assert len(blob)%KEY_BYTES==0
    return {blob[i:i+KEY_BYTES] for i in range(0,len(blob),KEY_BYTES)}

def build(db,path,ddl,indexes,page_size,old_only):
    fields,keys,fp,_=p.shape(db,m.TABLE)
    assert fields==["rowid","profile_id","account_id","company","contact_names","profile_url","source","enabled","first_seen","last_seen"]
    pred=m.cold_predicate(old_only)+" AND account_id IS NOT NULL AND COALESCE(profile_id=('account:'||account_id),0)"
    direct_archive_prefix_check=None
    if not old_only:
        prefix=list(itertools.islice(p.ordered(db,m.TABLE,fields,keys),1600))
        cutoff=prefix[-1][0]
        base=" AND account_id IS NOT NULL AND COALESCE(profile_id=('account:'||account_id),0) AND p.rowid>?"
        select="SELECT "+",".join("p."+p.q(x) for x in fields)+" FROM kufar_profiles p WHERE "
        older=list(itertools.islice(db.execute(select+m.cold_predicate(True)+base+" ORDER BY p.rowid",(cutoff,)),4224))
        all_rows=list(itertools.islice(db.execute(select+m.cold_predicate(False)+base+" ORDER BY p.rowid",(cutoff,)),4224))
        assert older==all_rows, "Existing direct archive prefix is not the first all-unreferenced profile segment"
        direct_archive_prefix_check={"rows":len(older),"matches_all_unreferenced_prefix":True}
    cols=",".join("p."+p.q(x) for x in fields)
    target=m.setup(path,ddl,indexes,page_size)
    target.execute(DDL)
    hot=list(db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE NOT ("+pred+") ORDER BY p.rowid"))
    insert="INSERT INTO kufar_profiles("+",".join(map(p.q,fields))+") VALUES("+",".join("?" for _ in fields)+")"
    target.executemany(insert,hot)
    buckets=collections.defaultdict(list)
    for row in db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE "+pred+" ORDER BY p.rowid"):
        bucket,tag=fingerprint(row[2]);buckets[bucket].append(row)
    count=0;blocks=0;compressed=0;membership_bytes=0;max_block=0
    for bucket,rows in sorted(buckets.items()):
        for j in range(0,len(rows),MAX_ROWS):
            part=rows[j:j+MAX_ROWS];blob,digest=m.pack(part)
            index=b"".join(sorted(fingerprint(r[2])[1] for r in part))
            assert len(index)==len(part)*KEY_BYTES
            target.execute("INSERT INTO compact_profile_buckets VALUES(?,?,?,?,?,?)",(bucket,j//MAX_ROWS,index,blob,digest,len(part)))
            blocks+=1;count+=len(part);compressed+=len(blob);membership_bytes+=len(index);max_block=max(max_block,len(blob))
    target.commit();assert target.execute("PRAGMA integrity_check").fetchone()==("ok",)
    assert list(p.ordered(target,m.TABLE,fields,keys))==hot
    assert count+len(hot)==db.execute("SELECT COUNT(*) FROM kufar_profiles").fetchone()[0]
    # Exact full readback and fingerprint lookup for every archived account.
    checked=0;max_rows_in_bucket=0;max_blocks_in_bucket=0
    start=time.monotonic()
    for bucket,expected in sorted(buckets.items()):
        data=target.execute("SELECT block_number,membership,payload,sha256,row_count FROM compact_profile_buckets WHERE bucket_id=? ORDER BY block_number",(bucket,)).fetchall()
        full=[];index=[]
        for number,member,blob,digest,n in data:
            assert number==len(index) and len(member)==n*KEY_BYTES
            raw=gzip.decompress(blob);assert hashlib.sha256(raw).hexdigest()==digest
            rows=[tuple(r) for r in json.loads(raw)];assert len(rows)==n<=MAX_ROWS
            assert member==b"".join(sorted(fingerprint(r[2])[1] for r in rows))
            index.append((memberships(member),rows,{r[2]:r for r in rows}))
            full.extend(rows)
        assert full==expected
        for row in expected:
            actual_bucket,tag=fingerprint(row[2]);assert actual_bucket==bucket
            matches=[by_id[row[2]] for tags,_,by_id in index if tag in tags and row[2] in by_id]
            assert matches==[row],"Fingerprint false negative or duplicate"
            checked+=1
        max_rows_in_bucket=max(max_rows_in_bucket,len(expected));max_blocks_in_bucket=max(max_blocks_in_bucket,len(data))
    assert checked==count
    missing_cases=10000;filter_positives=0
    for i in range(missing_cases):
        account="synthetic-absent-"+str(i)
        bucket,tag=fingerprint(account)
        data=target.execute("SELECT membership,payload FROM compact_profile_buckets WHERE bucket_id=?",(bucket,)).fetchall()
        for index,blob in data:
            if tag in memberships(index):
                filter_positives+=1
                assert not any(r[2]==account for r in json.loads(gzip.decompress(blob)))
    result={"hot_profiles":len(hot),"archived_profiles":count,"buckets":len(buckets),"blocks":blocks,"compressed_payload_bytes":compressed,"membership_bytes":membership_bytes,"database_bytes_including_hot":p.size(target),"max_rows_in_bucket":max_rows_in_bucket,"max_blocks_in_bucket":max_blocks_in_bucket,"max_compressed_block":max_block,"exact_lookups_verified":checked,"missing_lookup_cases":missing_cases,"fingerprint_false_positives_on_sample":filter_positives,"verification_seconds_local":round(time.monotonic()-start,2),"estimated_archive_insert_rows_excluding_progress":blocks,"direct_archive_prefix_check":direct_archive_prefix_check,"no_d1_requests":True}
    target.close();return result

def main():
    assert os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    raw=Path("backup/bir-backup.enc").read_bytes();assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp);db=p.sqlite.connect(str(root/"source.sqlite"));db.executescript(dump.decode());del dump
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        ddl=db.execute("SELECT sql FROM sqlite_schema WHERE name=?",(m.TABLE,)).fetchone()[0]
        indexes=[r[0] for r in db.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND tbl_name=? AND sql IS NOT NULL ORDER BY name",(m.TABLE,))]
        page_size=db.execute("PRAGMA page_size").fetchone()[0]
        m.ref_inventory(db)
        report={"no_production_writes":True,"source_sha256":b.SOURCE_HASH,"models":{}}
        for name,old in (("older_than_30_days",True),("all_unreferenced",False)):
            value=build(db,root/(name+".sqlite"),ddl,indexes,page_size,old)
            report["models"][name]=value
            print("BUCKET_MODEL",name,json.dumps(value),flush=True)
        db.close()
    print("BUCKET_REPORT",json.dumps(report),flush=True)
    Path("profile-bucket-report.json").write_text(json.dumps(report,indent=2))
if __name__=="__main__":main()
