"""Append the remaining unreferenced profile blocks to the isolated candidate D1.
Never writes to the production database. Each bucket update is quota-bounded,
ledger-guarded, read back exactly, and resumable after an interrupted confirmation.
"""
import os,json,gzip,hashlib,tempfile,itertools,collections
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_profile_model as m
from bir_profile_archive_batch import read_marks as direct_marks
from bir_profile_archive_pilot import verify_archive_inventory
from bir_profile_bucket_batch import marks,bucket_inventory,make_blocks,mark,BUCKETS
from bir_profile_bucket_model import fingerprint,MAX_ROWS

DIRECT_COUNT=4224
EXISTING_GROUPED_COUNT=134330
EXISTING_BUCKETS=4096
MAX_COMPRESSED=40000

def verify_new_block(bucket,block):
    number,rows,member,member_sha,payload,digest=block
    result=b.query(
      "SELECT bucket_id,block_number,hex(membership) AS member,membership_sha256,hex(payload) AS packed,sha256,row_count "
      "FROM compact_profile_buckets WHERE bucket_id=? AND block_number=?",(bucket,number)
    )["results"]
    assert len(result)==1
    r=result[0]
    assert r["bucket_id"]==bucket and r["block_number"]==number
    assert r["membership_sha256"]==member_sha and r["sha256"]==digest and r["row_count"]==len(rows)
    assert bytes.fromhex(r["member"])==member and bytes.fromhex(r["packed"])==payload
    assert [tuple(x) for x in json.loads(gzip.decompress(bytes.fromhex(r["packed"]))) ]==rows

def report(data):
    print("PROFILE_BUCKET_EXTEND_BATCH",json.dumps(data),flush=True)
    Path("profile-bucket-extend-batch.json").write_text(json.dumps(data,indent=2))

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    limit=int(os.environ.get("BUCKET_EXTEND_COUNT","128"))
    assert 1<=limit<=512
    b.WRITE_BUDGET=4000
    b.READ_BUDGET=60000
    target=b.api()
    assert target["uuid"]==b.TARGET and target["name"]==b.TARGET_NAME and target["file_size"]<450_000_000
    if not b.quota():
        report({"status":"quota_stop_before_candidate_reads","candidate_size":target["file_size"],"production_writes":0})
        return
    direct=direct_marks()
    assert direct and all(x["verified"]==1 for x in direct)
    direct_count=sum(x["row_count"] for x in direct)
    assert direct_count==DIRECT_COUNT
    verify_archive_inventory()
    old_marks=marks()
    bucket_inventory(old_marks,direct_count,False)
    assert len(old_marks)==BUCKETS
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
        fields,keys,fp,nidx=p.shape(db,m.TABLE)
        assert fields==["rowid","profile_id","account_id","company","contact_names","profile_url","source","enabled","first_seen","last_seen"]
        first=next(x for x in manifest["parts"] if x["stage"]=="data" and x["table"]==m.TABLE)
        prefix=list(itertools.islice(p.ordered(db,m.TABLE,fields,keys),first["rows"]))
        assert len(prefix)==1600
        cutoff=prefix[-1][0]
        cols=",".join("p."+p.q(x) for x in fields)
        old_pred=m.cold_predicate(True)+" AND account_id IS NOT NULL AND profile_id=('account:'||account_id) AND p.rowid>?"
        old_rows=list(db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE "+old_pred+" ORDER BY p.rowid",(cutoff,)))
        assert len(old_rows)==DIRECT_COUNT+EXISTING_GROUPED_COUNT
        direct_rows=old_rows[:DIRECT_COUNT]
        old_group_rows=old_rows[DIRECT_COUNT:]
        old_groups=collections.defaultdict(list)
        for row in old_group_rows:old_groups[fingerprint(row[2])[0]].append(row)
        old_blocks={i:make_blocks(old_groups[i]) for i in range(BUCKETS)}
        assert sum(len(v) for v in old_blocks.values())==EXISTING_BUCKETS
        assert sum(len(v[0][1]) for v in old_blocks.values())==EXISTING_GROUPED_COUNT
        all_pred=m.cold_predicate(False)+" AND account_id IS NOT NULL AND profile_id=('account:'||account_id) AND p.rowid>?"
        all_rows=list(db.execute("SELECT "+cols+" FROM kufar_profiles p WHERE "+all_pred+" ORDER BY p.rowid",(cutoff,)))
        total_unreferenced=db.execute("SELECT COUNT(*) FROM kufar_profiles p WHERE "+m.cold_predicate(False)).fetchone()[0]
        prefix_unreferenced=db.execute("SELECT COUNT(*) FROM kufar_profiles p WHERE "+m.cold_predicate(False)+" AND p.rowid<=?",(cutoff,)).fetchone()[0]
        assert total_unreferenced==241945 and len(all_rows)==total_unreferenced-prefix_unreferenced
        old_ids={r[1] for r in old_rows}
        extras=[r for r in all_rows if r[1] not in old_ids]
        extra_groups=collections.defaultdict(list)
        for row in extras:extra_groups[fingerprint(row[2])[0]].append(row)
        appended={};final_marks=[];expected_meta={}
        for i in range(BUCKETS):
            blocks=[]
            for j,block in enumerate(make_blocks(extra_groups[i]),start=len(old_blocks[i])):
                blocks.append((j,*block[1:]))
            appended[i]=blocks
            full=old_blocks[i]+blocks
            final_marks.append(mark(i,full,direct_count,1))
            expected_meta[i]=[
              {"bucket_id":i,"block_number":x[0],"sha256":x[5],"membership_sha256":x[3],"row_count":len(x[1])}
              for x in full
            ]
        assert sum(len(x[1]) for v in appended.values() for x in v)==len(extras)
        assert all(len(x[1])<=MAX_ROWS and len(x[4])<MAX_COMPRESSED for v in appended.values() for x in v)
        profile_total=db.execute("SELECT COUNT(*) FROM kufar_profiles").fetchone()[0]
        hot_count=profile_total-direct_count-sum(x["row_count"] for x in final_marks)
        assert direct_count+sum(x["row_count"] for x in final_marks)==len(all_rows)
        db.close()
    current={x["bucket_id"]:x for x in old_marks}
    remote=b.query("SELECT bucket_id,block_number,sha256,membership_sha256,row_count FROM compact_profile_buckets ORDER BY bucket_id,block_number")["results"]
    remote_by={x["bucket_id"]:[] for x in range(BUCKETS)}
    for row in remote:remote_by[row["bucket_id"]].append(row)
    pending=[];todo=[];complete=[]
    for i in range(BUCKETS):
        old_mark=mark(i,old_blocks[i],direct_count,1)
        full_mark=final_marks[i]
        pending_mark={**full_mark,"verified":0}
        cur=current[i]
        if cur==old_mark:
            expected=expected_meta[i][:len(old_blocks[i])]
            todo.append(i) if appended[i] else complete.append(i)
        elif cur==pending_mark or cur==full_mark:
            expected=expected_meta[i]
            if cur==pending_mark:pending.append(i)
            else:complete.append(i)
        else:
            raise RuntimeError("Bucket progress differs from both verified old and expected full states: "+str(i))
        assert remote_by[i]==expected,"Candidate bucket metadata mismatch: "+str(i)
    assert len(todo)+len(pending)+len(complete)==BUCKETS
    bucket_inventory(old_marks,direct_count,False)
    if pending:
        chosen=pending[:limit]
        mode="verify_pending"
    else:
        chosen=todo[:limit]
        mode="append_new"
    if not chosen:
        report({"status":"bucket_extension_complete","additional_profiles":len(extras),"archived_profiles":direct_count+sum(x["row_count"] for x in final_marks),"hot_profiles":hot_count,"candidate_size":b.api()["file_size"],"production_writes":0})
        return
    before=b.api()["file_size"]
    meta=None
    if mode=="append_new":
        statements=[]
        for i in chosen:
            for block in appended[i]:
                number,rows,member,member_sha,payload,digest=block
                values=(i,number,member,member_sha,payload,digest,len(rows))
                statements.append("INSERT INTO compact_profile_buckets VALUES("+",".join(map(p.literal,values))+")")
            old=mark(i,old_blocks[i],direct_count,1)
            new=final_marks[i]
            sql=("UPDATE bir_compact_bucket_progress SET bucket_sha256="+p.literal(new["bucket_sha256"])+
                 ",row_count="+str(new["row_count"])+",block_count="+str(new["block_count"])+",verified=0 "+
                 "WHERE bucket_id="+str(i)+" AND source_sha256="+p.literal(b.SOURCE_HASH)+
                 " AND direct_count="+str(direct_count)+" AND bucket_sha256="+p.literal(old["bucket_sha256"])+
                 " AND row_count="+str(old["row_count"])+" AND block_count="+str(old["block_count"])+" AND verified=1")
            statements.append(sql)
        assert all(len((x+";").encode())<=p.MAX_SQL_BYTES for x in statements)
        if len(statements)*2>b.WRITE_BUDGET:
            raise RuntimeError("Prepared extension exceeds configured write budget")
        if not b.quota():
            report({"status":"quota_stop_before_extension_import","buckets":chosen,"candidate_size":before,"production_writes":0})
            return
        print("PROFILE_BUCKET_EXTEND_START",json.dumps({"buckets":chosen,"additional_profiles":sum(sum(len(x[1]) for x in appended[i]) for i in chosen),"statements":len(statements)}),flush=True)
        meta=b.import_native(b.sql_bytes(statements))
        print("PROFILE_BUCKET_EXTEND_IMPORT_META",json.dumps({k:meta.get(k) for k in ("rows_read","rows_written","size_after","changes")}),flush=True)
        assert meta["rows_written"]<=b.WRITE_BUDGET and meta["rows_read"]<=b.READ_BUDGET
    # If quota reserve is no longer available, leave the new blocks pending;
    # the next run will resume by verifying them before any other bucket is touched.
    if not b.quota():
        report({"status":"verification_pending_quota_stop","mode":mode,"buckets":chosen,"native_import_meta":meta,"candidate_size":b.api()["file_size"],"production_writes":0})
        return
    # Verify every appended block byte-for-byte before setting the bucket ledger verified.
    post_import_marks={x["bucket_id"]:x for x in marks()}
    for i in chosen:
        for block in appended[i]:
            verify_new_block(i,block)
        assert post_import_marks[i]=={**final_marks[i],"verified":0}
    if not b.quota():
        report({"status":"verification_pending_quota_stop","mode":mode,"buckets":chosen,"native_import_meta":meta,"candidate_size":b.api()["file_size"],"production_writes":0})
        return
    for i in chosen:
        response=b.query("UPDATE bir_compact_bucket_progress SET verified=1 WHERE bucket_id=? AND bucket_sha256=? AND verified=0",(i,final_marks[i]["bucket_sha256"]))
        assert response["meta"]["changes"]==1
    final=marks()
    bucket_inventory(final,direct_count,True)
    for i in chosen:assert final[i]==final_marks[i]
    report({"status":"verified_bucket_extension_batch","mode":mode,"buckets":chosen,"new_profiles":sum(sum(len(x[1]) for x in appended[i]) for i in chosen) if mode=="append_new" else 0,"additional_profiles_total":len(extras),"additional_blocks_total":sum(len(v) for v in appended.values()),"archived_profiles_total":direct_count+sum(x["row_count"] for x in final_marks),"hot_profiles":hot_count,"candidate_before":before,"candidate_after":b.api()["file_size"],"native_import_meta":meta,"production_writes":0})

if __name__=="__main__":main()
