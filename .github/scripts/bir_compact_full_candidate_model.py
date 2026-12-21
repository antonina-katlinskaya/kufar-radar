"""Build and verify a complete compact SQLite candidate from the immutable snapshot.

This is an offline size model only: no Cloudflare D1 requests or mutations.
"""
import gzip,hashlib,json,itertools,os,tempfile
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_profile_model as m
import bir_compact_copy_continue as c
import bir_ads_packed_copy as ap
from bir_profile_archive_batch import source_blocks,pack_marks
from bir_profile_bucket_batch import mark,make_blocks,fingerprint,BUCKETS

PROFILE="kufar_profiles"
ADS="kufar_ads_live"
PROFILE_BLOCK_DDL="CREATE TABLE compact_profile_blocks(block_id INTEGER PRIMARY KEY,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL)"
PROFILE_LOOKUP_DDL="CREATE TABLE compact_profile_lookup(account_id TEXT PRIMARY KEY NOT NULL,block_id INTEGER NOT NULL,slot INTEGER NOT NULL) WITHOUT ROWID"
PROFILE_BUCKET_DDL="CREATE TABLE compact_profile_buckets(bucket_id INTEGER NOT NULL,block_number INTEGER NOT NULL,membership BLOB NOT NULL,membership_sha256 TEXT NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,PRIMARY KEY(bucket_id,block_number)) WITHOUT ROWID"
ADS_BLOCK_DDL="CREATE TABLE kufar_ads_cold_blocks(bucket_id INTEGER NOT NULL,block_no INTEGER NOT NULL,membership BLOB NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,row_count INTEGER NOT NULL,PRIMARY KEY(bucket_id,block_no)) WITHOUT ROWID"
ADS_INDEX_DDL="CREATE TABLE kufar_ads_profile_index(profile_id TEXT NOT NULL,block_no INTEGER NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,archived_count INTEGER NOT NULL,active_count INTEGER NOT NULL,inactive_count INTEGER NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(profile_id,block_no)) WITHOUT ROWID"

def db_size(db):
    return int(db.execute("PRAGMA page_count").fetchone()[0])*int(db.execute("PRAGMA page_size").fetchone()[0])

def insert_rows(target,table,fields,rows,batch_size=1000):
    if not rows:return 0
    sql="INSERT INTO "+p.q(table)+"("+",".join(map(p.q,fields))+") VALUES("+",".join("?" for _ in fields)+")"
    count=0;batch=[]
    for row in rows:
        batch.append(tuple(row))
        if len(batch)>=batch_size:
            target.executemany(sql,batch);count+=len(batch);batch=[]
    if batch:
        target.executemany(sql,batch);count+=len(batch)
    return count

def main():
    raw=Path("backup/bir-backup.enc").read_bytes()
    manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH==manifest["encrypted_backup_sha256"]
    assert manifest["backup_run_id"]==b.BACKUP_RUN and manifest["verified_local_replay"]
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        source=p.sqlite.connect(str(root/"source.sqlite"));source.executescript(dump.decode());del dump
        assert source.execute("PRAGMA integrity_check").fetchone()==("ok",)
        m.ref_inventory(source)
        profile_fields,profile_keys,profile_fp,profile_indexes=p.shape(source,PROFILE)
        prefix=list(itertools.islice(p.ordered(source,PROFILE,profile_fields,profile_keys),1600))
        cutoff=prefix[-1][0]
        direct_blocks=list(source_blocks(source,profile_fields,cutoff,33,old_only=False))
        assert len(direct_blocks)==33
        direct=[pack_marks(block,1) for block in direct_blocks]
        direct_count=sum(x["row_count"] for x in direct)
        predicate=m.cold_predicate(False)+" AND account_id IS NOT NULL AND COALESCE(profile_id=('account:'||account_id),0)"
        cols=",".join("p."+p.q(x) for x in profile_fields)
        archived=list(source.execute("SELECT "+cols+" FROM kufar_profiles p WHERE ("+predicate+") AND p.rowid>? ORDER BY p.rowid",(cutoff,)))
        groups={i:[] for i in range(BUCKETS)}
        for row in archived[direct_count:]:groups[fingerprint(row[2])[0]].append(row)
        grouped=[mark(i,make_blocks(groups[i]),direct_count,1) for i in range(BUCKETS)]
        profile_parts,profile_batches,archived_count=c.profile_plan(source,manifest,direct,grouped)
        hot_profiles=[row for part in profile_parts for row in profile_batches[part["part"]]]
        hot_count=len(hot_profiles)
        assert hot_count+archived_count==source.execute("SELECT COUNT(*) FROM kufar_profiles").fetchone()[0]

        ads_manifest_rows=next(x["rows"] for x in manifest["tables"] if x["table"]==ADS)
        ads_archive=ap.build_ads_archive(source,expected_rows=ads_manifest_rows)
        ads_parts,ads_prepared=ap.make_archive_parts(ads_archive,100000,part_size=250)
        data_parts=[x for x in manifest["parts"] if x["stage"]=="data"]
        autoincrement={row[0] for row in source.execute("SELECT name FROM sqlite_schema WHERE type='table' AND upper(sql) LIKE '%AUTOINCREMENT%'")}
        def write_cost(part):
            return int(part["estimated_row_and_index_writes"])+2+(int(part["rows"]) if part["table"] in autoincrement else 0)
        baseline_write_model=sum(write_cost(part) for part in data_parts)
        other_write_model=sum(write_cost(part) for part in data_parts if part["table"] not in (PROFILE,ADS))
        other_table_costs={}
        other_table_rows={}
        for part in data_parts:
            if part["table"] in (PROFILE,ADS):continue
            other_table_costs[part["table"]]=other_table_costs.get(part["table"],0)+write_cost(part)
            other_table_rows[part["table"]]=other_table_rows.get(part["table"],0)+int(part["rows"])
        other_table_write_ranking=[
            {"table":table,"rows":other_table_rows[table],"conservative_writes":cost}
            for table,cost in sorted(other_table_costs.items(),key=lambda item:item[1],reverse=True)
        ]
        profile_hot_write_model=sum(write_cost(part) for part in profile_parts)
        ads_packed_write_model=sum(write_cost(part) for part in ads_parts)
        direct_profile_archive_write_model=direct_count+3*len(direct_blocks)
        bucket_profile_archive_write_model=sum(x["block_count"] for x in grouped)*3
        compact_write_model=other_write_model+profile_hot_write_model+ads_packed_write_model+direct_profile_archive_write_model+bucket_profile_archive_write_model

        target=p.sqlite.connect(str(root/"compact-candidate.sqlite"))
        target.execute("PRAGMA page_size="+str(source.execute("PRAGMA page_size").fetchone()[0]))
        target.execute("PRAGMA journal_mode=DELETE")
        target.execute("PRAGMA synchronous=OFF")
        schema=p.schema(source)
        table_ddls=[x for x in schema if x[0]=="table"]
        index_ddls=[x for x in schema if x[0]=="index" and x[3]]
        for typ,name,table,ddl in table_ddls:target.execute(ddl)
        target.executescript(";\n".join((PROFILE_BLOCK_DDL,PROFILE_LOOKUP_DDL,PROFILE_BUCKET_DDL,ADS_BLOCK_DDL,ADS_INDEX_DDL))+";")

        copied={}
        for typ,name,table,ddl in table_ddls:
            if table in (PROFILE,ADS):continue
            fields,keys,fp,nidx=p.shape(source,table)
            copied[table]=insert_rows(target,table,fields,p.ordered(source,table,fields,keys))
        copied[PROFILE]=insert_rows(target,PROFILE,profile_fields,hot_profiles)

        # Direct profile archive: first 4,224 unreferenced accounts, compressed in 33 blocks.
        for block_id,rows,payload,digest in direct_blocks:
            target.execute("INSERT INTO compact_profile_blocks VALUES(?,?,?,?)",(block_id,payload,digest,len(rows)))
            target.executemany("INSERT INTO compact_profile_lookup VALUES(?,?,?)",[(str(row[2]),block_id,slot) for slot,row in enumerate(rows)])

        # Bucket profile archive: remaining unreferenced accounts, one block per bucket.
        bucket_profiles=0;bucket_payload_bytes=0;bucket_membership_bytes=0;bucket_rows=0
        for bucket in range(BUCKETS):
            blocks=make_blocks(groups[bucket])
            for number,rows,member,member_digest,payload,digest in blocks:
                target.execute("INSERT INTO compact_profile_buckets VALUES(?,?,?,?,?,?,?)",(bucket,number,member,member_digest,payload,digest,len(rows)))
                bucket_profiles+=len(rows);bucket_payload_bytes+=len(payload);bucket_membership_bytes+=len(member);bucket_rows+=1

        # All ads are retained in packed blocks; the indexed live table is empty.
        for row in ads_archive["block_rows"]:
            target.execute("INSERT INTO kufar_ads_cold_blocks VALUES(?,?,?,?,?,?)",row)
        for row in ads_archive["profile_index_rows"]:
            target.execute("INSERT INTO kufar_ads_profile_index VALUES(?,?,?,?,?,?,?,?)",row)
        copied[ADS]=0

        for typ,name,table,ddl in index_ddls:target.execute(ddl)
        target.commit()
        assert target.execute("PRAGMA integrity_check").fetchone()==("ok",)

        # Recheck all source/candidate row partitions and exact packed payloads.
        source_counts={table:int(source.execute("SELECT COUNT(*) FROM "+p.q(table)).fetchone()[0]) for _,_,table,_ in table_ddls}
        for table,n in copied.items():
            if table not in (PROFILE,ADS):assert n==source_counts[table]
        assert copied[PROFILE]==hot_count
        assert copied[ADS]==0
        assert direct_count+bucket_profiles==archived_count
        assert bucket_rows==BUCKETS
        assert sum(x[5] for x in ads_archive["block_rows"])==source_counts[ADS]
        assert sum(x[4] for x in ads_archive["profile_index_rows"])==source_counts[ADS]
        assert target.execute("SELECT COUNT(*) FROM kufar_ads_live").fetchone()[0]==0
        assert target.execute("SELECT COUNT(*) FROM kufar_ads_cold_blocks").fetchone()[0]==len(ads_archive["block_rows"])
        assert target.execute("SELECT COUNT(*) FROM kufar_ads_profile_index").fetchone()[0]==len(ads_archive["profile_index_rows"])
        assert target.execute("SELECT COUNT(*) FROM compact_profile_blocks").fetchone()[0]==len(direct_blocks)
        assert target.execute("SELECT COUNT(*) FROM compact_profile_lookup").fetchone()[0]==direct_count
        assert target.execute("SELECT COUNT(*) FROM compact_profile_buckets").fetchone()[0]==bucket_rows

        # Byte-for-byte verification of every stored ads block and profile block.
        for bucket,block_no,membership,payload,digest,row_count in ads_archive["block_rows"]:
            row=target.execute("SELECT membership,payload,sha256,row_count FROM kufar_ads_cold_blocks WHERE bucket_id=? AND block_no=?",(bucket,block_no)).fetchone()
            assert row==(membership,payload,digest,row_count)
        for profile_id,block_no,payload,digest,archived_n,active_n,inactive_n,updated_at in ads_archive["profile_index_rows"]:
            row=target.execute("SELECT payload,sha256,archived_count,active_count,inactive_count,updated_at FROM kufar_ads_profile_index WHERE profile_id=? AND block_no=?",(profile_id,block_no)).fetchone()
            assert row==(payload,digest,archived_n,active_n,inactive_n,updated_at)

        source_bytes=db_size(source);candidate_bytes=db_size(target)
        report={
          "snapshot_date":m.SNAPSHOT_DATE,
          "source_database_bytes":source_bytes,
          "compact_candidate_bytes":candidate_bytes,
          "saved_bytes":source_bytes-candidate_bytes,
          "saved_percent":round((source_bytes-candidate_bytes)*100/source_bytes,2),
          "source_table_rows":sum(source_counts.values()),
          "profile_source_rows":source_counts[PROFILE],
          "profile_hot_rows":hot_count,
          "profile_direct_archive_rows":direct_count,
          "profile_bucket_archive_rows":bucket_profiles,
          "profile_bucket_rows":bucket_rows,
          "ads_source_rows":source_counts[ADS],
          "ads_live_rows_after":0,
          "ads_archive_block_rows":len(ads_archive["block_rows"]),
          "ads_profile_index_rows":len(ads_archive["profile_index_rows"]),
          "ads_packed_payload_bytes":sum(len(x[3]) for x in ads_archive["block_rows"]),
          "ads_membership_bytes":sum(len(x[2]) for x in ads_archive["block_rows"]),
          "baseline_conservative_write_model":baseline_write_model,
          "compact_conservative_write_model":compact_write_model,
          "other_tables_write_model":other_write_model,
          "other_table_write_ranking":other_table_write_ranking,
          "hot_profiles_write_model":profile_hot_write_model,
          "direct_profile_archive_write_model":direct_profile_archive_write_model,
          "bucket_profile_archive_write_model":bucket_profile_archive_write_model,
          "packed_ads_write_model":ads_packed_write_model,
          "write_reduction_factor":round(baseline_write_model/compact_write_model,2),
          "estimated_days_at_70000_writes_per_day":round(compact_write_model/70000,2),
          "profile_bucket_payload_bytes":bucket_payload_bytes,
          "profile_bucket_membership_bytes":bucket_membership_bytes,
          "other_tables_preserved_exactly":True,
          "integrity_check":"ok",
          "production_reads":0,
          "production_writes":0
        }
        print("FULL_COMPACT_CANDIDATE_REPORT",json.dumps(report),flush=True)
        Path("full-compact-candidate-report.json").write_text(json.dumps(report,indent=2))
        source.close();target.close()

if __name__=="__main__":
    main()
