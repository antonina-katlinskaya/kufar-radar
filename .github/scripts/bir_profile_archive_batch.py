"""Resumable bounded lossless profile archive migration into candidate D1.

Only the immutable snapshot is read. Block IDs are consecutive in source rowid
order, excluding original profile prefix already loaded. Existing progress is
checked against source and remote block metadata. Pending blocks are verified
before further import. No production writes or deletes.
"""
import os,json,gzip,hashlib,tempfile,itertools
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_profile_model as m
from bir_profile_archive_pilot import ARCHIVE_OBJECTS,verify_archive_schema,verify_archive_inventory

BATCH_BLOCKS=32
BLOCK_ROWS=128
b.WRITE_BUDGET=4500
b.READ_BUDGET=100000

def read_marks():
    rows=b.query("SELECT block_id,source_sha256,payload_sha256,row_count,verified FROM bir_compact_profile_progress ORDER BY block_id")["results"]
    assert [r["block_id"] for r in rows]==list(range(1,len(rows)+1)), "Archive ledger gap"
    assert all(r["source_sha256"]==b.SOURCE_HASH and r["verified"] in (0,1) and 0<r["row_count"]<=BLOCK_ROWS for r in rows)
    # Pending tail only, allowing restart after any confirmation.
    assert [r["verified"] for r in rows]==sorted([r["verified"] for r in rows],reverse=True)
    return rows

def source_blocks(db,fields,cutoff,limit,old_only=True):
    pred=m.cold_predicate(old_only)+" AND account_id IS NOT NULL AND profile_id=('account:'||account_id) AND p.rowid>?"
    cur=db.execute("SELECT "+",".join("p."+p.q(x) for x in fields)+" FROM kufar_profiles p WHERE "+pred+" ORDER BY p.rowid",(cutoff,))
    for bid in range(1,limit+1):
        rows=list(itertools.islice(cur,BLOCK_ROWS))
        if not rows: break
        payload,digest=m.pack(rows)
        yield bid,rows,payload,digest

def pack_marks(block,verified):
    bid,rows,_,digest=block
    return {"block_id":bid,"source_sha256":b.SOURCE_HASH,"payload_sha256":digest,"row_count":len(rows),"verified":verified}

def inventory(marks):
    verify_archive_schema()
    remote=b.query("SELECT block_id,sha256,row_count FROM compact_profile_blocks ORDER BY block_id")["results"]
    assert remote==[{"block_id":r["block_id"],"sha256":r["payload_sha256"],"row_count":r["row_count"]} for r in marks], "Block metadata mismatch"
    count=b.query("SELECT COUNT(*) AS n FROM compact_profile_lookup")["results"][0]["n"]
    assert count==sum(r["row_count"] for r in marks), "Archive lookup count mismatch"

def verify_block(block):
    bid,rows,payload,digest=block
    r=b.query("SELECT block_id,hex(payload) AS packed,sha256,row_count FROM compact_profile_blocks WHERE block_id=?",(bid,))["results"]
    assert len(r)==1 and r[0]["sha256"]==digest and r[0]["row_count"]==len(rows)
    assert bytes.fromhex(r[0]["packed"])==payload
    assert [tuple(x) for x in json.loads(gzip.decompress(bytes.fromhex(r[0]["packed"]))) ]==rows
    got={}
    for i in range(0,len(rows),40):
        acc=[r[2] for r in rows[i:i+40]]
        marks=",".join("?" for _ in acc)
        result=b.query("SELECT account_id,block_id,slot FROM compact_profile_lookup WHERE account_id IN ("+marks+")",acc)["results"]
        for x in result:got[x["account_id"]]=(x["block_id"],x["slot"])
        ids=[r[1] for r in rows[i:i+40]]
        assert not b.query("SELECT profile_id FROM kufar_profiles WHERE profile_id IN ("+marks+") OR account_id IN ("+marks+")",ids+acc)["results"], "Archive/hot overlap"
    assert got=={r[2]:(bid,slot) for slot,r in enumerate(rows)}

def statements(block):
    bid,rows,payload,digest=block
    ins=lambda table,values:"INSERT INTO "+table+" VALUES("+",".join(map(p.literal,values))+")"
    yield ins("compact_profile_blocks",(bid,payload,digest,len(rows)))
    for slot,r in enumerate(rows):yield ins("compact_profile_lookup",(r[2],bid,slot))
    yield ins("bir_compact_profile_progress",(bid,b.SOURCE_HASH,digest,len(rows),0))

def report(x):
    print("ARCHIVE_BATCH_REPORT",json.dumps(x),flush=True)
    Path("profile-archive-batch-report.json").write_text(json.dumps(x,indent=2))

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    target=b.api();assert target["uuid"]==b.TARGET and target["name"]==b.TARGET_NAME
    assert target["file_size"]<450_000_000
    if not b.quota():report({"status":"quota_stop","production_writes":0});return
    if b.query("SELECT name FROM sqlite_schema WHERE name IN ('compact_profile_buckets','bir_compact_bucket_progress')")["results"]:
        report({"status":"grouped_archive_active","production_writes":0});return
    old=read_marks();assert len(old)>=1, "Pilot required"
    old_count=sum(r["row_count"] for r in old)
    b.READ_BUDGET=max(100000,3*old_count+40000)
    if not b.quota():report({"status":"quota_stop","production_writes":0});return
    inventory(old)
    raw=Path("backup/bir-backup.enc").read_bytes();manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH==manifest["encrypted_backup_sha256"]
    assert manifest["backup_run_id"]==b.BACKUP_RUN and manifest["verified_local_replay"]
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    pending=[r["block_id"] for r in old if r["verified"]==0]
    assert len(pending)<=BATCH_BLOCKS
    with tempfile.TemporaryDirectory() as tmp:
        db=p.sqlite.connect(str(Path(tmp)/"source.sqlite"));db.executescript(dump.decode());del dump
        assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
        _,_,_,objects,_=b.prepare(db,manifest);m.ref_inventory(db)
        fields,keys,fp,_=p.shape(db,m.TABLE)
        assert fields==["rowid","profile_id","account_id","company","contact_names","profile_url","source","enabled","first_seen","last_seen"]
        first=next(x for x in manifest["parts"] if x["stage"]=="data" and x["table"]=="kufar_profiles")
        prefix=list(itertools.islice(p.ordered(db,m.TABLE,fields,keys),first["rows"]));assert len(prefix)==1600
        cutoff=prefix[-1][0]
        pred=m.cold_predicate(True)+" AND account_id IS NOT NULL AND profile_id=('account:'||account_id) AND p.rowid>?"
        total=db.execute("SELECT COUNT(*) FROM kufar_profiles p WHERE "+pred,(cutoff,)).fetchone()[0]
        chosen=[];seen=0;last_confirmed=None
        for block in source_blocks(db,fields,cutoff,len(old)+(0 if pending else BATCH_BLOCKS)):
            bid=block[0];seen=bid
            if bid<=len(old):
                assert old[bid-1]==pack_marks(block,old[bid-1]["verified"]), "Source ledger digest mismatch"
                if old[bid-1]["verified"]:last_confirmed=block
                if bid in pending:chosen.append(block)
            else:chosen.append(block)
        assert seen>=len(old)
        db.close()
    actual={(r["type"],r["name"],r["tbl_name"]) for r in b.query("SELECT type,name,tbl_name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV'")["results"]}
    assert actual==objects|ARCHIVE_OBJECTS
    ledger=b.query("SELECT part_id,loaded_rows,total_rows,prefix_sha256,part_sha256,source_sha256 FROM bir_compact_copy_progress WHERE table_name='kufar_profiles'")["results"]
    assert ledger==[{"part_id":first["part"],"loaded_rows":1600,"total_rows":1600,"prefix_sha256":first["sha256"],"part_sha256":first["sha256"],"source_sha256":b.SOURCE_HASH}]
    assert b.query("SELECT COUNT(*) AS n,MAX(rowid) AS last FROM kufar_profiles")["results"]==[{"n":1600,"last":cutoff}]
    if last_confirmed:verify_block(last_confirmed)
    before=b.api()["file_size"];meta=None
    if not chosen:
        verify_archive_inventory()
        assert old_count==total
        report({"status":"archive_complete","archive_total":old_count,"eligible":total,"production_writes":0});return
    if not pending:
        # No overlap before import: both hot original and already archived account IDs.
        for block in chosen:
            _,rows,_,_=block
            for i in range(0,len(rows),40):
                part=rows[i:i+40];acc=[r[2] for r in part];ids=[r[1] for r in part];q=",".join("?" for _ in acc)
                assert not b.query("SELECT profile_id FROM kufar_profiles WHERE account_id IN ("+q+") OR profile_id IN ("+q+")",acc+ids)["results"]
                assert not b.query("SELECT account_id FROM compact_profile_lookup WHERE account_id IN ("+q+")",acc)["results"]
        lines=[line for block in chosen for line in statements(block)]
        assert all(len((s+";").encode())<=p.MAX_SQL_BYTES for s in lines)
        assert len(lines)+len(chosen)<=b.WRITE_BUDGET
        if not b.quota():report({"status":"quota_stop","archive_total":old_count,"eligible":total,"production_writes":0});return
        print("ARCHIVE_BATCH_START",json.dumps({"blocks":[chosen[0][0],chosen[-1][0]],"new_profiles":sum(len(x[1]) for x in chosen)}),flush=True)
        meta=b.import_native(b.sql_bytes(lines))
        print("ARCHIVE_BATCH_META",json.dumps({k:meta.get(k) for k in ("rows_read","rows_written","size_after","changes")}),flush=True)
        assert meta["rows_written"]+len(chosen)<=b.WRITE_BUDGET
        expected=old+[pack_marks(x,0) for x in chosen]
    else:expected=old
    assert read_marks()==expected
    inventory(expected)
    for block in chosen:
        verify_block(block)
        bid=block[0]
        assert b.query("UPDATE bir_compact_profile_progress SET verified=1 WHERE block_id=? AND verified=0",(bid,))["meta"]["changes"]==1
    final=read_marks()
    assert final==[{**r,"verified":1} for r in expected]
    verify_archive_inventory()
    new_count=sum(r["row_count"] for r in final)
    report({"status":"verified_archive_batch","new_profiles":new_count-old_count,"archive_total":new_count,"eligible":total,"blocks":len(final),"new_block_count":len(chosen) if not pending else 0,"verified_this_run":sum(len(x[1]) for x in chosen),"compressed_bytes_this_run":sum(len(x[2]) for x in chosen),"candidate_before":before,"candidate_after":b.api()["file_size"],"native_import_meta":meta,"confirmation_writes":len(chosen),"original_profiles_deleted":0,"production_writes":0})

if __name__=="__main__":main()
