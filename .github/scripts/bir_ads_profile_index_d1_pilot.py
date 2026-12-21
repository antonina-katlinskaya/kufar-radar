"""Quota-guarded native D1 pilot for packed ads plus compact profile index.
Uses one disposable test D1 database only. Never reads or writes production D1.
"""
import gzip, hashlib, json, os, collections
from pathlib import Path
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
from bir_ads_packed_model import load_snapshot, fingerprint, pack_block, MAX_ROWS, MAX_COMPRESSED_BYTES

DB_ID=os.environ["CF_D1_TEST_DATABASE_ID"]
DB_NAME="bir-packed-cost-pilot-20261221"
TABLE="kufar_ads_live"
SAMPLE_ROWS=500
BUCKET_BITS=10
KEY_BYTES=8
INDEX_MAX_COMPRESSED=30000
INDEX_MAX_IDS=3000

def main():
    assert os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    b.TARGET=DB_ID
    b.TARGET_NAME=DB_NAME
    b.BASE=b.ROOT+"/accounts/"+b.ACCOUNT+"/d1/database/"+DB_ID
    b.WRITE_BUDGET=3000
    b.READ_BUDGET=50000
    target=b.api()
    assert target["uuid"]==DB_ID and target["name"]==DB_NAME
    if target["file_size"]>65536:
        print("ADS_PROFILE_INDEX_D1_PILOT_REPORT",json.dumps({"status":"test_database_not_empty","test_database_bytes":target["file_size"],"production_writes":0}),flush=True)
        return
    source,manifest,source_hash=load_snapshot()
    fields,keys,fp_fields,nindexes=p.shape(source,TABLE)
    all_rows=list(p.ordered(source,TABLE,fields,keys))
    sample=all_rows[:SAMPLE_ROWS]
    assert len(sample)==SAMPLE_ROWS
    ad_pos,profile_pos,present_pos=(fields.index(x) for x in ("ad_id","profile_id","present"))
    table_ddl=source.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name=?",(TABLE,)).fetchone()[0]
    index_ddls=list(source.execute("SELECT name,sql FROM sqlite_schema WHERE type='index' AND tbl_name=? AND sql IS NOT NULL ORDER BY name",(TABLE,)))
    baseline_ddl=table_ddl.replace("CREATE TABLE "+TABLE,"CREATE TABLE baseline_ads",1)
    lines=[baseline_ddl]
    for name,ddl in index_ddls:
        lines.append(ddl.replace("CREATE INDEX "+name,"CREATE INDEX pilot_"+name,1).replace(" ON "+TABLE+"("," ON baseline_ads(",1))
    prefix="INSERT INTO baseline_ads("+",".join(map(p.q,fields))+") VALUES("
    lines += [prefix+",".join(map(p.literal,row))+")" for row in sample]
    assert all(len((line+";").encode())<=p.MAX_SQL_BYTES for line in lines)

    if not b.quota():
        print("ADS_PROFILE_INDEX_D1_PILOT_REPORT",json.dumps({"status":"quota_stop_before_writes","production_writes":0,"test_database_writes":0}),flush=True)
        return
    baseline_meta=b.import_native(b.sql_bytes(lines))
    assert b.query("SELECT COUNT(*) AS n FROM baseline_ads")["results"]==[{"n":SAMPLE_ROWS}]

    buckets=collections.defaultdict(list)
    profiles=collections.defaultdict(lambda:{"active":[],"inactive":[]})
    for row in sample:
        ad_id=str(row[ad_pos]);profile_id=str(row[profile_pos])
        buckets[fingerprint(ad_id)[0]].append(row)
        profiles[profile_id]["active" if int(row[present_pos])==1 else "inactive"].append(ad_id)

    packed_lines=["CREATE TABLE kufar_ads_cold_blocks(bucket_id INTEGER NOT NULL,block_no INTEGER NOT NULL,membership BLOB NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,PRIMARY KEY(bucket_id,block_no)) WITHOUT ROWID",
      "CREATE TABLE kufar_ads_profile_index(profile_id TEXT NOT NULL,block_no INTEGER NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,archived_count INTEGER NOT NULL,active_count INTEGER NOT NULL,inactive_count INTEGER NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(profile_id,block_no)) WITHOUT ROWID"]
    expected_blocks={}
    block_count=0
    for bucket,rows in sorted(buckets.items()):
        start=0;block_no=0
        while start<len(rows):
            end=min(start+MAX_ROWS,len(rows))
            while True:
                part=rows[start:end];payload,digest=pack_block(part)
                if len(payload)<=MAX_COMPRESSED_BYTES:break
                end=start+max(1,(end-start)//2)
            member=b"".join(sorted(fingerprint(r[ad_pos])[1] for r in part))
            line="INSERT INTO kufar_ads_cold_blocks VALUES("+",".join(map(p.literal,(bucket,block_no,member,payload,digest,len(part))))+")"
            assert len((line+";").encode())<=p.MAX_SQL_BYTES
            packed_lines.append(line)
            expected_blocks[(bucket,block_no)]=(part,member,payload,digest)
            block_count+=1;start=end;block_no+=1
    expected_indexes={}
    for profile_id,state in sorted(profiles.items()):
        active=sorted(state["active"]);inactive=sorted(state["inactive"])
        assert not set(active).intersection(inactive)
        entries=[(True,value) for value in active]+[(False,value) for value in inactive]
        for block_no,start in enumerate(range(0,len(entries),INDEX_MAX_IDS)):
            part=entries[start:start+INDEX_MAX_IDS]
            block_active=[value for is_active,value in part if is_active]
            block_inactive=[value for is_active,value in part if not is_active]
            raw=json.dumps({"v":1,"active":block_active,"inactive":block_inactive},ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()
            payload=gzip.compress(raw,compresslevel=9,mtime=0)
            assert len(payload)<=INDEX_MAX_COMPRESSED
            digest=hashlib.sha256(raw).hexdigest()
            values=(profile_id,block_no,payload,digest,len(part),len(block_active),len(block_inactive),"2026-12-21T00:00:00Z")
            line="INSERT INTO kufar_ads_profile_index VALUES("+",".join(map(p.literal,values))+")"
            assert len((line+";").encode())<=p.MAX_SQL_BYTES
            packed_lines.append(line)
            expected_indexes[(profile_id,block_no)]=(block_active,block_inactive,payload,digest)

    packed_expected_writes=block_count+len(expected_indexes)
    baseline_reads=int(baseline_meta.get("rows_read",0) or 0)
    baseline_writes=int(baseline_meta.get("rows_written",0) or 0)
    b.WRITE_BUDGET=max(0,3000-baseline_writes)
    # Reserve the remaining read budget for packed import readback and exact lookup checks.
    b.READ_BUDGET=max(0,50000-baseline_reads-SAMPLE_ROWS-2000)
    if packed_expected_writes>b.WRITE_BUDGET or not b.quota():
        report={"status":"quota_stop_after_baseline","production_writes":0,"baseline_meta":{k:baseline_meta.get(k) for k in ("rows_read","rows_written","size_after")},"packed_expected_writes":packed_expected_writes,"remaining_write_budget":b.WRITE_BUDGET}
        print("ADS_PROFILE_INDEX_D1_PILOT_REPORT",json.dumps(report),flush=True)
        return
    packed_meta=b.import_native(b.sql_bytes(packed_lines))
    assert int(packed_meta.get("rows_written",0) or 0)<=packed_expected_writes

    remote=b.query("SELECT bucket_id,block_no,hex(membership) AS member,hex(payload) AS packed,sha256,row_count FROM kufar_ads_cold_blocks ORDER BY bucket_id,block_no")["results"]
    rebuilt=[]
    for item in remote:
        key=(item["bucket_id"],item["block_no"])
        assert key in expected_blocks
        part,member,payload,digest=expected_blocks[key]
        assert bytes.fromhex(item["member"])==member and bytes.fromhex(item["packed"])==payload
        raw=gzip.decompress(bytes.fromhex(item["packed"]))
        assert hashlib.sha256(raw).hexdigest()==item["sha256"]==digest
        restored=[tuple(x) for x in json.loads(raw)]
        assert len(restored)==item["row_count"] and restored==part
        rebuilt.extend(restored)
    assert sorted(rebuilt,key=lambda x:x[0])==sample

    index_rows=b.query("SELECT profile_id,block_no,hex(payload) AS packed,sha256,archived_count,active_count,inactive_count FROM kufar_ads_profile_index ORDER BY profile_id,block_no")["results"]
    assert len(index_rows)==len(expected_indexes)
    for item in index_rows:
        key=(item["profile_id"],item["block_no"])
        active,inactive,payload,digest=expected_indexes[key]
        raw=gzip.decompress(bytes.fromhex(item["packed"]))
        assert hashlib.sha256(raw).hexdigest()==item["sha256"]==digest
        state=json.loads(raw)
        assert state=={"v":1,"active":active,"inactive":inactive}
        assert item["archived_count"]==len(active)+len(inactive)
        assert item["active_count"]==len(active) and item["inactive_count"]==len(inactive)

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

    total_packed_writes=packed_meta["rows_written"]
    report={
      "status":"native_d1_packed_archive_and_profile_index_verified",
      "database":DB_NAME,
      "sample_source_rows":SAMPLE_ROWS,
      "profile_count":len(profiles),
      "profile_index_rows":len(expected_indexes),
      "profile_index_active_ids":sum(len(x["active"]) for x in profiles.values()),
      "profile_index_inactive_ids":sum(len(x["inactive"]) for x in profiles.values()),
      "archive_blocks":block_count,
      "indexed_native_import":{k:baseline_meta.get(k) for k in ("rows_read","rows_written","size_after","changes")},
      "packed_archive_and_profile_index_import":{k:packed_meta.get(k) for k in ("rows_read","rows_written","size_after","changes")},
      "indexed_writes_per_source_row":round(baseline_meta["rows_written"]/SAMPLE_ROWS,4),
      "packed_plus_index_writes_per_source_row":round(total_packed_writes/SAMPLE_ROWS,6),
      "measured_write_reduction_factor":round(baseline_meta["rows_written"]/total_packed_writes,2),
      "all_archive_rows_restored_exactly":len(rebuilt)==SAMPLE_ROWS,
      "all_profile_indexes_verified":True,
      "sql_blob_lookup_checks":lookup_checks,
      "production_reads":0,
      "production_writes":0,
      "test_database_only":True
    }
    print("ADS_PROFILE_INDEX_D1_PILOT_REPORT",json.dumps(report),flush=True)
    Path("ads-profile-index-d1-pilot-report.json").write_text(json.dumps(report,indent=2))
    source.close()

if __name__=="__main__":main()
