"""Fresh independently encrypted pre-cutover recovery snapshot.

The original database stays live and unsealed. The export is a point in time,
not the final cut anchor. Only ciphertext is published. No D1 table DML.
"""
import contextlib,gzip,json,os,re,time,urllib.request
from datetime import datetime,timezone,timedelta
from pathlib import Path
import pysqlite3 as sqlite
from rehearsal.stage27.envelope import canonical,sha
from rehearsal.stage27.verify import database_fingerprint,restore_sql
from rehearsal.stage29.sparse_checkpoint import archive_index,check_refs,write_db,write_asset,publish_atomic
from rehearsal.stage29.daily_checkpoint import account_usage,allowance
from rehearsal.stage29.runtime_entry import ORIGINAL
from rehearsal.stage29.prepare_inactive_roles import BINDINGS
from rehearsal.stage28.d1_overlay_transport import D1Rest
def export_sql(account,token):
    e=BINDINGS["baseline"]
    db=D1Rest(account,token,e["id"],readonly=True,expected_name=e["name"],allowed_ids={e["id"]})
    if db.query("SELECT name FROM sqlite_schema WHERE name='stage29_baseline_seal'"):
        raise RuntimeError("Pre-cut backup requires unsealed baseline")
    return export_pinned_baseline(account,token)

def export_pinned_baseline(account,token):
    """Transport only; callers must enforce the appropriate sealed/unsealed gate."""
    e=BINDINGS["baseline"]
    url="https://api.cloudflare.com/client/v4/accounts/"+account+"/d1/database/"+e["id"]+"/export"
    body={"output_format":"polling","dump_options":{"compatibility":"sqlite3_cli_only"}}
    start=datetime.now(timezone.utc).isoformat()
    for _ in range(180):
        req=urllib.request.Request(url,data=json.dumps(body).encode(),headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
        with urllib.request.urlopen(req,timeout=60) as f:d=json.load(f)
        if not d.get("success"):raise RuntimeError("Export rejected")
        result=d["result"]
        if result["status"]=="complete":break
        if result["status"]!="active":raise RuntimeError("Unexpected export status")
        body["current_bookmark"]=result["at_bookmark"]
        time.sleep(3)
    else:raise RuntimeError("Export timed out")
    try:
        # Signed URL is never printed.
        with urllib.request.urlopen(result["result"]["signed_url"],timeout=180) as f:raw=f.read(750_000_001)
    except Exception:raise RuntimeError("Signed export download failed") from None
    if len(raw)>750_000_000:raise RuntimeError("Unexpected export size")
    if raw.startswith(b"\x1f\x8b"):raw=gzip.decompress(raw)
    return raw,start,datetime.now(timezone.utc).isoformat()
def build(source,archive,recipients,destination,start,end):
    packets=[(r["metadata"],gzip.compress(canonical(r["packet"]))) for r in json.loads((archive/"packets.json").read_bytes())]
    archives={"bir-raw-history-01":archive/"bir-raw-history-01.sqlite"}
    index,report=archive_index(packets,archives)
    with contextlib.closing(sqlite.connect(source.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        fp=database_fingerprint(db)
        if set(fp["tables"])!=ORIGINAL:raise RuntimeError("Unexpected source tables")
        refs=check_refs(db,index)
        latest=db.execute("SELECT MAX(checked_at) FROM bir_scans WHERE status='ok'").fetchone()[0]
        if not latest:raise RuntimeError("No successful scan in backup")
    meta={"snapshot_kind":"precut-unsealed","export_started_at":start,"export_finished_at":end}
    def produce(out):
        assets=[write_db(out,"baseline",source,meta,recipients)]
        for role,path in archives.items():assets.append(write_db(out,role,path,meta,recipients))
        pack=[{"metadata":m,"packet":json.loads(gzip.decompress(p))} for m,p in packets]
        assets.append(write_asset(out,"packets.krb",canonical(pack),{**meta,"kind":"sparse-archive-packets"},recipients))
        return {"version":1,"type":"precut-recovery",**meta,"latest_successful_bir_scan":latest,"source_fingerprint":sha(canonical(fp)),"source_rows":fp["rows"],"source_tables":len(fp["tables"]),"archive_refs":refs,"packet_report":report,"files":assets}
    return publish_atomic(destination,produce)
def main():
    import sys
    if os.getenv("STAGE29_PRECUT_EXPORT")!="1" or os.getenv("GITHUB_REPOSITORY")!="antonina-katlinskaya/kufar-radar":raise RuntimeError("Explicit pre-cut export required")
    root,archive,out=map(Path,sys.argv[1:4])
    account=os.environ["CF_ACCOUNT_ID"];token=os.environ["CF_D1_API_TOKEN"]
    # Only for a single supervised pre-cut export. A separately retrieved
    # short-lived account observation is not a permanent quota bypass.
    # The recurring checkpoint still requires its own live analytics access.
    evidence=os.getenv("STAGE29_SUPERVISED_QUOTA")
    if evidence:
        item=json.loads(evidence)
        if set(item)!={"observed_at","date","read","write","groups"}:raise ValueError("Invalid supervised evidence")
        observed=datetime.fromisoformat(item.pop("observed_at").replace("Z","+00:00"))
        groups=item.pop("groups")
        now=datetime.now(timezone.utc)
        if not 0<= (now-observed).total_seconds()<=900 or not 1<=groups<100:raise ValueError("Stale or incomplete supervised analytics")
        # Require larger reserves to cover changes since the observation.
        if item["read"]>3500000 or item["write"]>70000:raise RuntimeError("Insufficient supervised headroom")
        usage=item
    else:usage=account_usage(account,os.environ["CF_D1_ANALYTICS_TOKEN"])
    allowance(usage,100000)
    raw,start,end=export_sql(account,token)
    source=root/"precut.sqlite"
    with contextlib.closing(restore_sql(gzip.compress(raw),source,sqlite)) as db:assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    del raw
    rec=json.loads(Path("rehearsal/stage27/recipients.json").read_bytes())["recipients"]
    m=build(source,archive,rec,out,start,end)
    print("STAGE29_PRECUT_BACKUP "+json.dumps({k:m[k] for k in ("source_rows","source_tables","latest_successful_bir_scan","archive_refs","packet_report","export_started_at","export_finished_at")}|{"manifest_sha256":sha((out/"manifest.json").read_bytes()),"ciphertext_bytes":sum(x["bytes"] for x in m["files"]),"recipients":len(rec),"source_dml_writes":0,"final_cut":False},sort_keys=True),flush=True)
if __name__=="__main__":main()
