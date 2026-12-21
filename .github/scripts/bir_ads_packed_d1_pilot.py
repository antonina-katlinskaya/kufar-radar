"""Quota-guarded native D1 comparison: indexed rows versus packed blocks.
Uses a disposable test database only. No production or compact-candidate writes.
"""
import gzip, hashlib, json, os, tempfile, collections
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p

DB_ID=os.environ["CF_D1_TEST_DATABASE_ID"]
DB_NAME="bir-packed-cost-pilot-20261221"
TABLE="kufar_ads_live"
SAMPLE_ROWS=500
BUCKET_BITS=10
KEY_BYTES=8
MAX_ROWS=128
MAX_COMPRESSED=38000

def fingerprint(value):
    h=hashlib.sha256(str(value).encode()).digest()
    return int.from_bytes(h[:2],"big")>>(16-BUCKET_BITS),h[:KEY_BYTES]

def pack(rows):
    raw=json.dumps(rows,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()
    return gzip.compress(raw,compresslevel=9,mtime=0),hashlib.sha256(raw).hexdigest()

def load_source():
    raw=Path("backup/bir-backup.enc").read_bytes()
    manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and hashlib.sha256(raw).hexdigest()==manifest["encrypted_backup_sha256"]==b.SOURCE_HASH
    assert manifest["verified_local_replay"] and manifest["backup_run_id"]==b.BACKUP_RUN
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    db=p.sqlite.connect(":memory:")
    db.executescript(dump.decode())
    assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
    return db

def main():
    b.TARGET=DB_ID
    b.TARGET_NAME=DB_NAME
    b.BASE=b.ROOT+"/accounts/"+b.ACCOUNT+"/d1/database/"+DB_ID
    b.WRITE_BUDGET=5000
    b.READ_BUDGET=50000
    target=b.api()
    assert target["uuid"]==DB_ID and target["name"]==DB_NAME and target["file_size"]<=65536
    source=load_source()
    fields,keys,fp_fields,nindexes=p.shape(source,TABLE)
    ad_pos=fields.index("ad_id")
    all_rows=list(p.ordered(source,TABLE,fields,keys))
    sample=all_rows[:SAMPLE_ROWS]
    assert len(sample)==SAMPLE_ROWS
    table_ddl=source.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name=?",(TABLE,)).fetchone()[0]
    index_ddls=list(source.execute("SELECT name,sql FROM sqlite_schema WHERE type='index' AND tbl_name=? AND sql IS NOT NULL ORDER BY name",(TABLE,)))
    baseline_ddl=table_ddl.replace("CREATE TABLE "+TABLE,"CREATE TABLE baseline_ads",1)
    lines=[baseline_ddl]
    for name,ddl in index_ddls:
        lines.append(ddl.replace("CREATE INDEX "+name,"CREATE INDEX pilot_"+name,1).replace(" ON "+TABLE+"("," ON baseline_ads(",1))
    prefix="INSERT INTO baseline_ads("+",".join(map(p.q,fields))+") VALUES("
    lines += [prefix+ ",".join(map(p.literal,row))+")" for row in sample]
    assert all(len((x+";").encode())<=p.MAX_SQL_BYTES for x in lines)

    if not b.quota():
        print("D1_PACKED_PILOT_REPORT",json.dumps({"status":"quota_stop","production_writes":0,"test_database_writes":0}),flush=True)
        return
    before_baseline=b.api()["file_size"]
    baseline_meta=b.import_native(b.sql_bytes(lines))
    assert b.query("SELECT COUNT(*) AS n FROM baseline_ads")["results"]==[{"n":SAMPLE_ROWS}]

    buckets=collections.defaultdict(list)
    for row in sample:
        buckets[fingerprint(row[ad_pos])[0]].append(row)
    packed_lines=["CREATE TABLE kufar_ads_cold_blocks(bucket_id INTEGER NOT NULL,block_no INTEGER NOT NULL,membership BLOB NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,PRIMARY KEY(bucket_id,block_no)) WITHOUT ROWID"]
    expected={}
    block_count=0
    for bucket,rows in sorted(buckets.items()):
        start=0;block_no=0
        while start<len(rows):
            end=min(start+MAX_ROWS,len(rows))
            while True:
                part=rows[start:end]
                payload,digest=pack(part)
                if len(payload)<=MAX_COMPRESSED:break
                end=start+max(1,(end-start)//2)
            member=b"".join(sorted(fingerprint(r[ad_pos])[1] for r in part))
            packed_lines.append("INSERT INTO kufar_ads_cold_blocks VALUES("+",".join(map(p.literal,(bucket,block_no,member,payload,digest,len(part))) )+")")
            assert len((packed_lines[-1]+";").encode())<=p.MAX_SQL_BYTES
            expected[(bucket,block_no)]=(part,member,payload,digest)
            block_count+=1;start=end;block_no+=1
    if not b.quota():
        print("D1_PACKED_PILOT_REPORT",json.dumps({"status":"quota_stop_after_baseline","production_writes":0,"baseline_meta":baseline_meta}),flush=True)
        return
    before_packed=b.api()["file_size"]
    packed_meta=b.import_native(b.sql_bytes(packed_lines))

    remote=b.query("SELECT bucket_id,block_no,hex(membership) AS member,hex(payload) AS packed,sha256,row_count FROM kufar_ads_cold_blocks ORDER BY bucket_id,block_no")["results"]
    rebuilt=[]
    for row in remote:
        bucket=row["bucket_id"];number=row["block_no"];member=bytes.fromhex(row["member"]);payload=bytes.fromhex(row["packed"])
        raw=gzip.decompress(payload)
        assert hashlib.sha256(raw).hexdigest()==row["sha256"]
        restored=[tuple(x) for x in json.loads(raw)]
        assert len(restored)==row["row_count"] and (bucket,number) in expected
        part,exp_member,exp_payload,digest=expected[(bucket,number)]
        assert member==exp_member and payload==exp_payload and restored==part
        rebuilt.extend(restored)
    assert sorted(rebuilt,key=lambda x:x[0])==sample

    lookup_checks=0
    for row in sample[::10]:
        bucket,tag=fingerprint(row[ad_pos])
        found=b.query("SELECT hex(payload) AS packed,sha256,row_count FROM kufar_ads_cold_blocks WHERE bucket_id=? AND instr(membership,X'"+tag.hex()+"')>0",(bucket,))["results"]
        exact=[]
        for item in found:
            raw=gzip.decompress(bytes.fromhex(item["packed"]))
            assert hashlib.sha256(raw).hexdigest()==item["sha256"]
            exact.extend(tuple(x) for x in json.loads(raw) if x[ad_pos]==row[ad_pos])
        assert exact==[tuple(row)]
        lookup_checks+=1

    report={
      "status":"native_d1_packed_vs_indexed_verified",
      "database":DB_NAME,
      "sample_source_rows":SAMPLE_ROWS,
      "source_table_index_count":nindexes,
      "indexed_native_import":{k:baseline_meta.get(k) for k in ("rows_read","rows_written","size_after","changes")},
      "packed_native_import":{k:packed_meta.get(k) for k in ("rows_read","rows_written","size_after","changes")},
      "indexed_writes_per_source_row":round(baseline_meta["rows_written"]/SAMPLE_ROWS,4),
      "packed_writes_per_source_row":round(packed_meta["rows_written"]/SAMPLE_ROWS,6),
      "measured_write_reduction_factor":round(baseline_meta["rows_written"]/packed_meta["rows_written"],2),
      "packed_blocks":block_count,
      "packed_rows_per_block_average":round(SAMPLE_ROWS/block_count,2),
      "indexed_db_bytes_before":before_baseline,
      "packed_db_bytes_before":before_packed,
      "database_bytes_after":b.api()["file_size"],
      "exact_all_rows_restored":len(rebuilt)==SAMPLE_ROWS,
      "sql_instr_blob_lookup_checks":lookup_checks,
      "production_reads":0,
      "production_writes":0,
      "candidate_database_writes":0,
      "test_database_only":True
    }
    print("D1_PACKED_PILOT_REPORT",json.dumps(report),flush=True)
    Path("d1-packed-pilot-report.json").write_text(json.dumps(report,indent=2))
    source.close()

if __name__=="__main__":main()
