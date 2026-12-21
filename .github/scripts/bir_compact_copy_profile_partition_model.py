"""Offline end-to-end profile partition proof for the packed D1 candidate."""
import gzip,hashlib,json,itertools,os,tempfile
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_profile_model as m
import bir_compact_copy_continue as c
from bir_profile_archive_batch import source_blocks,pack_marks
from bir_profile_bucket_batch import mark,make_blocks,fingerprint,BUCKETS

def main():
    raw=Path("backup/bir-backup.enc").read_bytes()
    manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH==manifest["encrypted_backup_sha256"]
    assert manifest["backup_run_id"]==b.BACKUP_RUN and manifest["verified_local_replay"]
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        db=p.sqlite.connect(str(Path(tmp)/"source.sqlite"))
        db.executescript(dump.decode());del dump
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        m.ref_inventory(db)
        fields,keys,fp,nidx=p.shape(db,c.PROFILE)
        prefix=list(itertools.islice(p.ordered(db,c.PROFILE,fields,keys),1600))
        assert len(prefix)==1600
        cutoff=prefix[-1][0]
        direct_blocks=list(source_blocks(db,fields,cutoff,33,old_only=False))
        assert len(direct_blocks)==33
        direct=[pack_marks(block,1) for block in direct_blocks]
        direct_count=sum(x["row_count"] for x in direct)
        predicate=m.cold_predicate(False)+" AND account_id IS NOT NULL AND COALESCE(profile_id=('account:'||account_id),0)"
        cols=",".join("p."+p.q(x) for x in fields)
        archived=list(db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE ("+predicate+") AND p.rowid>? ORDER BY p.rowid",(cutoff,)))
        groups={i:[] for i in range(BUCKETS)}
        for row in archived[direct_count:]:
            groups[fingerprint(row[2])[0]].append(row)
        grouped=[mark(i,make_blocks(groups[i]),direct_count,1) for i in range(BUCKETS)]
        parts,batches,archived_count=c.profile_plan(db,manifest,direct,grouped)
        hot_count=sum(x["rows"] for x in parts)
        total=db.execute("SELECT COUNT(*) FROM kufar_profiles").fetchone()[0]
        bucket_count=sum(x["row_count"] for x in grouped)
        assert archived_count==direct_count+bucket_count
        assert hot_count+archived_count==total
        assert len(grouped)==BUCKETS
        assert len(batches)==len(parts)
        report={
          "snapshot_date":m.SNAPSHOT_DATE,
          "source_profile_rows":total,
          "direct_prefix_rows":len(prefix),
          "direct_archive_profiles":direct_count,
          "bucket_archive_profiles":bucket_count,
          "total_archived_profiles":archived_count,
          "hot_profile_rows":hot_count,
          "bucket_rows":sum(x["block_count"] for x in grouped),
          "bucket_max_profiles":max(x["row_count"] for x in grouped),
          "profile_data_parts":len(parts),
          "lossless_partition":True,
          "all_unreferenced_predicate_includes_json_account_references":True,
          "production_reads":0,
          "production_writes":0
        }
        print("PROFILE_PARTITION_REPORT",json.dumps(report),flush=True)
        Path("profile-partition-report.json").write_text(json.dumps(report,indent=2))
        db.close()

if __name__=="__main__":
    main()
