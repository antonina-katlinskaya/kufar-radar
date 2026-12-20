"""Read-only planner for the remaining Bir compact-copy tables.
No D1 mutations. Computes per-table remaining rows and conservative write estimates
from the verified encrypted snapshot and current candidate counts.
"""
import gzip, hashlib, json, os, tempfile
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_plan as plan
import bir_compact_copy_bootstrap as boot

def main():
    assert os.environ["CF_ACCOUNT_ID"] == boot.ACCOUNT
    raw=Path("backup/bir-backup.enc").read_bytes()
    manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4] == b"BIR1"
    assert hashlib.sha256(raw).hexdigest() == boot.SOURCE_HASH == manifest["encrypted_backup_sha256"]
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as td:
        src=plan.sqlite.connect(str(Path(td)/"source.sqlite"))
        src.executescript(dump.decode()); del dump
        assert src.execute("PRAGMA integrity_check").fetchone()==("ok",)
        schema=plan.schema(src)
        tables=[n for typ,n,_,_ in schema if typ=="table" and n!="_cf_KV"]
        target=boot.api()
        assert target["uuid"]==boot.TARGET and target["name"]==boot.TARGET_NAME
        # Count verified compressed archives as migrated profile rows.
        archived_profiles = 0
        for ledger in ("bir_compact_bucket_progress", "bir_compact_profile_progress"):
            got=boot.query("SELECT COALESCE(SUM(row_count),0) AS n FROM "+plan.q(ledger)+" WHERE verified=1")["results"]
            archived_profiles += got[0]["n"]
        rows=[]
        for table in tables:
            source_count=src.execute("SELECT COUNT(*) FROM "+plan.q(table)).fetchone()[0]
            try:
                got=boot.query("SELECT COUNT(*) AS n FROM "+plan.q(table))["results"]
                target_count=got[0]["n"]
            except Exception:
                target_count=None
            if target_count is None:
                rows.append({"table":table,"source_rows":source_count,"candidate_rows":None,"remaining_rows":None,"status":"candidate_table_missing"})
                continue
            if target_count>source_count:
                raise RuntimeError("Candidate has more rows than snapshot in "+table+"; investigate before transfer")
            fields,keys,fingerprint_fields,nidx=plan.shape(src,table)
            archived_for_table = archived_profiles if table == "kufar_profiles" else 0
            remaining=max(0,source_count-target_count-archived_for_table)
            if target_count+archived_for_table>source_count:
                raise RuntimeError("Candidate plus verified archive exceeds snapshot rows in "+table)
            # Upper estimate: one base-row write plus each current secondary index.
            rows.append({"table":table,"source_rows":source_count,"candidate_rows":target_count,
                         "verified_archived_rows":archived_for_table,
                         "remaining_rows":remaining,"secondary_indexes":nidx,
                         "estimated_row_plus_index_writes":remaining*(1+nidx),
                         "status":"already_present" if remaining==0 else "pending"})
        report={"status":"read_only_plan","source_backup_sha256":boot.SOURCE_HASH,
                "backup_run_id":boot.BACKUP_RUN,"candidate":boot.TARGET_NAME,
                "candidate_size_bytes":target["file_size"],"verified_archived_profiles":archived_profiles,
                "tables":rows,
                "remaining_rows":sum(x["remaining_rows"] or 0 for x in rows),
                "estimated_writes_upper_model":sum(x["estimated_row_plus_index_writes"] or 0 for x in rows),
                "production_writes":0,
                "next_gate":"Review per-table plan and design bounded native-import batches; no rows changed."}
        Path("remaining-transfer-plan.json").write_text(json.dumps(report,indent=2))
        print(json.dumps(report,ensure_ascii=False),flush=True)

if __name__=="__main__": main()
