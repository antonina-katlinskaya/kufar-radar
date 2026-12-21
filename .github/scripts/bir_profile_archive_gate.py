"""Tiny quota-guarded gate before the full compact-copy continuation validator."""
import json,os
import bir_compact_copy_bootstrap as b

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT
    b.WRITE_BUDGET=0
    b.READ_BUDGET=1000
    target=b.api()
    if target["uuid"]!=b.TARGET or target["name"]!=b.TARGET_NAME:
        raise RuntimeError("Candidate identity mismatch")
    if not b.quota():
        result={"status":"quota_stop_before_archive_gate","candidate_size":target["file_size"],"production_writes":0}
    else:
        progress=b.query("SELECT COUNT(*) AS buckets,COALESCE(SUM(row_count),0) AS archived_rows,COALESCE(SUM(block_count),0) AS blocks,SUM(CASE WHEN verified=1 THEN 1 ELSE 0 END) AS verified FROM bir_compact_bucket_progress")["results"][0]
        tables={
          "bucket_blocks":b.query("SELECT COUNT(*) AS n FROM compact_profile_buckets")["results"][0]["n"],
          "direct_lookup":b.query("SELECT COUNT(*) AS n FROM compact_profile_lookup")["results"][0]["n"],
          "direct_blocks":b.query("SELECT COUNT(*) AS n FROM compact_profile_blocks")["results"][0]["n"],
        }
        ready=(progress=={"buckets":4096,"archived_rows":236398,"blocks":8192,"verified":4096}
               and tables=={"bucket_blocks":8192,"direct_lookup":4224,"direct_blocks":33})
        result={"status":"profile_archive_ready" if ready else "profile_archive_incomplete",
                "bucket_progress":progress,"archive_tables":tables,
                "candidate_size":target["file_size"],"production_writes":0}
    print("PROFILE_ARCHIVE_GATE",json.dumps(result),flush=True)
    with open("profile-archive-gate.json","w") as f:json.dump(result,f,indent=2)
if __name__=="__main__":main()
