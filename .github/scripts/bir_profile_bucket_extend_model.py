"""Offline/read-only plan to extend existing old-only profile buckets to all unreferenced profiles.
No candidate mutations and no production D1 writes.
"""
import os,json,gzip,hashlib,tempfile,itertools,collections
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_profile_model as m
from bir_profile_archive_batch import read_marks as direct_marks,source_blocks,pack_marks
from bir_profile_archive_pilot import verify_archive_inventory
from bir_profile_bucket_batch import marks,bucket_inventory,make_blocks,mark,BUCKETS
from bir_profile_bucket_model import fingerprint,MAX_ROWS

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    target=b.api();assert target["uuid"]==b.TARGET and target["name"]==b.TARGET_NAME
    if not b.quota():
        raise RuntimeError("Quota reserve does not allow a read-only model audit")
    direct=direct_marks();assert direct and all(x["verified"]==1 for x in direct)
    direct_count=sum(x["row_count"] for x in direct)
    verify_archive_inventory()
    old_marks=marks();bucket_inventory(old_marks,direct_count)
    assert len(old_marks)==BUCKETS and all(x["verified"]==1 and x["block_count"]==1 for x in old_marks)
    remote=b.query("SELECT bucket_id,block_number,sha256,membership_sha256,row_count FROM compact_profile_buckets ORDER BY bucket_id,block_number")["results"]
    assert len(remote)==BUCKETS
    raw=Path("backup/bir-backup.enc").read_bytes();manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH==manifest["encrypted_backup_sha256"]
    assert manifest["backup_run_id"]==b.BACKUP_RUN and manifest["verified_local_replay"]
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        db=p.sqlite.connect(str(Path(tmp)/"source.sqlite"));db.executescript(dump.decode());del dump
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        m.ref_inventory(db)
        fields,keys,fp,nidx=p.shape(db,m.TABLE)
        assert fields==["rowid","profile_id","account_id","company","contact_names","profile_url","source","enabled","first_seen","last_seen"]
        first=next(x for x in manifest["parts"] if x["stage"]=="data" and x["table"]==m.TABLE)
        prefix=list(itertools.islice(p.ordered(db,m.TABLE,fields,keys),first["rows"]))
        assert len(prefix)==1600
        cutoff=prefix[-1][0]
        cols=",".join("p."+p.q(x) for x in fields)
        old_pred=m.cold_predicate(True)+" AND account_id IS NOT NULL AND profile_id=('account:'||account_id) AND p.rowid>?"
        old_rows=list(db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE "+old_pred+" ORDER BY p.rowid",(cutoff,)))
        assert len(old_rows)==direct_count+sum(x["row_count"] for x in old_marks)
        direct_rows=old_rows[:direct_count]
        old_group_rows=old_rows[direct_count:]
        # The first direct rows must exactly match the existing direct block ledger.
        for block,expected in zip(source_blocks(db,fields,cutoff,len(direct)),direct,strict=True):
            assert pack_marks(block,1)==expected
        old_groups=collections.defaultdict(list)
        for row in old_group_rows:old_groups[fingerprint(row[2])[0]].append(row)
        old_blocks={i:make_blocks(old_groups[i]) for i in range(BUCKETS)}
        expected_remote=[]
        for i in range(BUCKETS):
            blocks=old_blocks[i]
            assert len(blocks)==1 and blocks[0][0]==0
            expected_remote.append({"bucket_id":i,"block_number":0,"sha256":blocks[0][5],"membership_sha256":blocks[0][3],"row_count":len(blocks[0][1])})
            assert mark(i,blocks,direct_count,1)==old_marks[i]
        assert remote==expected_remote,"Existing candidate bucket payload metadata does not match source snapshot"
        all_pred=m.cold_predicate(False)+" AND account_id IS NOT NULL AND profile_id=('account:'||account_id) AND p.rowid>?"
        all_rows=list(db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE "+all_pred+" ORDER BY p.rowid",(cutoff,)))
        total_unreferenced=db.execute("SELECT COUNT(*) FROM kufar_profiles p WHERE "+m.cold_predicate(False)).fetchone()[0]
        prefix_unreferenced=db.execute("SELECT COUNT(*) FROM kufar_profiles p WHERE "+m.cold_predicate(False)+" AND p.rowid<=?",(cutoff,)).fetchone()[0]
        assert len(all_rows)==total_unreferenced-prefix_unreferenced
        old_ids={r[1] for r in old_rows}
        extras=[r for r in all_rows if r[1] not in old_ids]
        assert len(all_rows)==241945-1575
        extra_groups=collections.defaultdict(list)
        for row in extras:extra_groups[fingerprint(row[2])[0]].append(row)
        appended={};final_marks=[];new_meta=[]
        for i in range(BUCKETS):
            blocks=[]
            for j,block in enumerate(make_blocks(extra_groups[i]),start=len(old_blocks[i])):
                blocks.append((j,*block[1:]))
            appended[i]=blocks
            full=old_blocks[i]+blocks
            final_marks.append(mark(i,full,direct_count,1))
            for block in blocks:
                new_meta.append({"bucket_id":i,"block_number":block[0],"sha256":block[5],"membership_sha256":block[3],"row_count":len(block[1])})
        profile_total=db.execute("SELECT COUNT(*) FROM kufar_profiles").fetchone()[0]
        assert profile_total==247869
        assert direct_count+sum(x["row_count"] for x in final_marks)==len(all_rows)
        assert sum(len(v) for v in appended.values())==len(new_meta)
        assert sum(len(x[1]) for v in appended.values() for x in v)==len(extras)
        assert all(len(x[1])<=MAX_ROWS and len(x[4])<40000 for v in appended.values() for x in v)
        # The bootstrap prefix stays hot, even if some of its market rows are unreferenced.
        hot_count=profile_total-direct_count-sum(x["row_count"] for x in final_marks)
        assert hot_count==profile_total-(total_unreferenced-prefix_unreferenced)
        db.close()
    out={
      "status":"incremental_bucket_extension_model_verified",
      "snapshot_sha256":b.SOURCE_HASH,
      "snapshot_profile_rows":profile_total,
      "bootstrap_prefix_kept_hot":1600,
      "existing_direct_archived_profiles":direct_count,
      "existing_grouped_archived_profiles":sum(x["row_count"] for x in old_marks),
      "existing_grouped_blocks":len(remote),
      "total_unreferenced_market_profiles":total_unreferenced,
      "unreferenced_profiles_kept_in_bootstrap_prefix":prefix_unreferenced,
      "additional_unreferenced_profiles":len(extras),
      "additional_bucket_blocks":len(new_meta),
      "buckets_with_additional_blocks":sum(bool(v) for v in appended.values()),
      "max_additional_blocks_in_one_bucket":max((len(v) for v in appended.values()),default=0),
      "max_additional_rows_in_one_bucket_block":max((len(x[1]) for v in appended.values() for x in v),default=0),
      "additional_compressed_payload_bytes":sum(len(x[4]) for v in appended.values() for x in v),
      "additional_membership_bytes":sum(len(x[2]) for v in appended.values() for x in v),
      "final_direct_archived_profiles":direct_count,
      "final_grouped_archived_profiles":sum(x["row_count"] for x in final_marks),
      "final_archived_profiles":direct_count+sum(x["row_count"] for x in final_marks),
      "final_hot_profiles":hot_count,
      "exact_old_archive_metadata_matches_snapshot":True,
      "all_additional_blocks_repacked_and_checksummed":True,
      "candidate_size_before":target["file_size"],
      "candidate_writes":0,
      "production_reads":0,
      "production_writes":0,
      "next_gate":"Run quota-bounded append-only candidate batches; verify each new block and updated bucket ledger before continuing snapshot transfer."
    }
    Path("profile-bucket-extension-model.json").write_text(json.dumps(out,indent=2))
    print("PROFILE_BUCKET_EXTENSION_MODEL",json.dumps(out),flush=True)
if __name__=="__main__":main()
