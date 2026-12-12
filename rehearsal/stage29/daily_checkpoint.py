"""Daily sparse checkpoint driver; no mutations of D1 or scheduling.

The live entrypoint needs an explicit enabled config, pinned independently
encrypted anchor, and account analytics permission. The read allowance is
conservative, not a reservation: other account jobs may consume quota.
"""
import json,os,contextlib,tempfile,urllib.request
from datetime import datetime,timezone
from pathlib import Path
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage29.runtime_entry import Runtime,validate_config
from rehearsal.stage29.capture_delta import capture,CaptureBudget
from rehearsal.stage29.sparse_checkpoint import load_anchor_manifest,write_delta
from rehearsal.stage27.envelope import sha

READ_RESERVE=500000
WRITE_RESERVE=10000
MAX_READS=100000
def allowance(usage,requested):
    if set(usage)!={"read","write","date"}:raise ValueError("Invalid usage report")
    if usage["date"]!=datetime.now(timezone.utc).date().isoformat():raise ValueError("Stale quota day")
    for k in ("read","write"):
        if type(usage[k]) is not int or usage[k]<0:raise ValueError("Invalid usage")
    if type(requested) is not int or not 1<=requested<=MAX_READS:raise ValueError("Invalid backup budget")
    if usage["write"]>=100000-WRITE_RESERVE:raise CaptureBudget("Account write reserve too low")
    result=min(requested,5000000-READ_RESERVE-usage["read"]-2000)
    if result<1000:raise CaptureBudget("Account read reserve too low")
    return result
def account_usage(account,token):
    import re
    if not re.fullmatch(r"[a-f0-9]{32}",account) or not token:raise ValueError("Invalid credentials")
    day=datetime.now(timezone.utc).date().isoformat()
    query="""query($a:string,$d:Date){viewer{accounts(filter:{accountTag:$a}){d1AnalyticsAdaptiveGroups(limit:100,filter:{date_geq:$d,date_leq:$d},orderBy:[date_ASC]){dimensions{date databaseId}sum{rowsRead rowsWritten}}}}}"""
    # GraphQL scalar names are case-sensitive; use the documented String type.
    query=query.replace("$a:string","$a:String")
    req=urllib.request.Request("https://api.cloudflare.com/client/v4/graphql",data=json.dumps({"query":query,"variables":{"a":account,"d":day}}).encode(),headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=30) as f:obj=json.load(f)
    if obj.get("errors"):raise RuntimeError("Account D1 quota analytics unavailable")
    accounts=obj["data"]["viewer"]["accounts"]
    if len(accounts)!=1:raise RuntimeError("Unverified account scope")
    rows=accounts[0]["d1AnalyticsAdaptiveGroups"]
    if not rows or len(rows)>=100 or any(r["dimensions"]["date"]!=day for r in rows):raise RuntimeError("Missing or incomplete account quota analytics")
    return {"date":day,"read":sum(r["sum"]["rowsRead"] for r in rows),"write":sum(r["sum"]["rowsWritten"] for r in rows)}
def checkpoint(rt,anchor,anchor_digest,recipients,destination,usage,requested=MAX_READS):
    budget=allowance(usage,requested)
    manifest,_=load_anchor_manifest(anchor,anchor_digest)
    if manifest["config"]!=rt.cfg:raise ValueError("Anchor runtime differs")
    dest=Path(destination)
    if dest.exists():raise FileExistsError("Checkpoint destination exists")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="daily-capture-",dir=dest.parent) as tmp:
        folder=Path(tmp)/"capture"
        report=capture(rt,folder,budget)
        stamp=datetime.now(timezone.utc).isoformat()
        # Do not publish a capture spanning the daily accounting boundary.
        if stamp[:10]!=usage["date"]:raise CaptureBudget("Quota day changed during capture")
        result=write_delta({r:folder/(r+".sqlite") for r in ("bir","ads","bridge","shared")},rt.cfg,anchor,anchor_digest,recipients,dest,stamp)
        return {"capture_rows":report["rows"],"capture_reads":report["read_usage"],"read_allowance":budget,"assets":len(result["files"]),"manifest_sha256":sha((dest/"manifest.json").read_bytes()),"production_writes":0}
def main():
    import sys
    if len(sys.argv)!=5 or os.getenv("STAGE29_CHECKPOINT_ENABLED")!="1":raise SystemExit("Explicit checkpoint opt-in, config, anchor, pinned digest and new destination required")
    config,anchor,digest,destination=sys.argv[1:]
    cfg=validate_config(json.loads(Path(config).read_bytes()))
    account=os.environ["CF_ACCOUNT_ID"];token=os.environ["CF_D1_API_TOKEN"]
    usage=account_usage(account,token)
    allowance(usage,MAX_READS)
    allowed={v["id"] for v in cfg["bindings"].values()}
    # Every physical connection is read-only, including all delta roles.
    clients={r:D1Rest(account,token,v["id"],readonly=True,expected_name=v["name"],allowed_ids=allowed) for r,v in cfg["bindings"].items()}
    rt=Runtime(cfg,clients)
    recipients=json.loads(Path("rehearsal/stage27/recipients.json").read_bytes())["recipients"]
    result=checkpoint(rt,anchor,digest,recipients,destination,usage)
    print("STAGE29_DAILY_CHECKPOINT "+json.dumps(result,sort_keys=True),flush=True)
if __name__=="__main__":main()
