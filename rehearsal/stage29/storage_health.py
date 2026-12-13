"""Read-only post-cutover health checks. No send, D1 mutation or scheduling."""
import json,re
from datetime import datetime,timezone,timedelta
from rehearsal.stage29.prepare_inactive_roles import BINDINGS
from rehearsal.stage29.runtime_entry import validate_config

def stamp(s):
    d=datetime.fromisoformat(s.replace("Z","+00:00"))
    if d.tzinfo is None:raise ValueError("Missing timezone")
    return d

def verified_config(raw):
    cfg=validate_config(json.loads(raw))
    if cfg["bindings"]!=BINDINGS:raise ValueError("Unexpected physical role identities")
    return cfg

def check_inventory(cfg,inventory):
    by_id={x["uuid"]:x for x in inventory}
    if len(by_id)!=len(inventory):raise ValueError("Duplicate database IDs")
    out={}
    for role,entry in cfg["bindings"].items():
        item=by_id.get(entry["id"])
        if not item or item["name"]!=entry["name"]:raise RuntimeError("Missing or changed role: "+role)
        size=int(item["file_size"])
        if size<0:raise ValueError("Invalid size")
        out[role]=size
    return out

def quota_check(api,account,token,now):
    if not re.fullmatch(r"[a-f0-9]{32}",account):raise ValueError("Wrong account")
    # Use completed UTC days. Today's incomplete total is informational.
    day=now.astimezone(timezone.utc).date()
    yesterday=day-timedelta(days=1)
    q='query { viewer { accounts(filter:{accountTag:"'+account+'"}) { d1AnalyticsAdaptiveGroups(limit:100,filter:{date_geq:"'+str(yesterday)+'",date_leq:"'+str(day)+'"},orderBy:[date_ASC]) { dimensions { date databaseId } sum { rowsRead rowsWritten } } } } }'
    response=api("https://api.cloudflare.com/client/v4/graphql",body={"query":q},token=token)
    if response.get("errors"):raise RuntimeError("Quota analytics error")
    accounts=response["data"]["viewer"]["accounts"]
    if len(accounts)!=1:raise RuntimeError("Wrong analytics scope")
    rows=accounts[0]["d1AnalyticsAdaptiveGroups"]
    if not rows or len(rows)>=100:raise RuntimeError("Incomplete analytics")
    totals={};seen=set()
    for x in rows:
        date=x["dimensions"]["date"];key=(date,x["dimensions"]["databaseId"])
        if date not in (str(day),str(yesterday)) or key in seen:raise RuntimeError("Unexpected analytics group")
        seen.add(key);t=totals.setdefault(date,{"read":0,"write":0})
        for dest,src in (("read","rowsRead"),("write","rowsWritten")):
            n=x["sum"][src]
            if type(n) is not int or n<0:raise ValueError("Invalid usage")
            t[dest]+=n
    if str(yesterday) not in totals:raise RuntimeError("Missing completed day")
    problems={}
    for date,t in totals.items():
        if t["read"]>=4500000 or t["write"]>=90000:
            problems["quota_reserve"]="Запас бесплатной квоты D1 снижен: "+date+" UTC, чтения "+str(t["read"])+", записи "+str(t["write"])+"."
    return totals,problems

def check_backup(api,repo,token,cfg,anchor_sha,now):
    if not re.fullmatch(r"[0-9a-f]{64}",anchor_sha):raise ValueError("Wrong anchor digest")
    root="https://api.github.com/repos/"+repo
    runs=api(root+"/actions/workflows/stage29-daily-checkpoint.yml/runs?branch=main&status=success&per_page=5",token=token)["workflow_runs"]
    for run in runs:
        if run.get("head_branch")!="main" or run.get("conclusion")!="success":continue
        jobs=api(root+"/actions/runs/"+str(run["id"])+"/jobs?per_page=100",token=token)
        if jobs.get("total_count",len(jobs["jobs"]))>len(jobs["jobs"]):raise RuntimeError("Incomplete jobs")
        job=next((j for j in jobs["jobs"] if j["name"]=="checkpoint" and j["conclusion"]=="success"),None)
        if not job:continue
        step=next((s for s in job["steps"] if s["name"]=="Publish only independently encrypted complete checkpoint" and s["conclusion"]=="success"),None)
        if not step:continue
        finished=stamp(run["updated_at"])
        if now-finished>timedelta(hours=36) or finished>now+timedelta(minutes=5):raise RuntimeError("Backup stale")
        # A successful skipped job is not a backup. Require actual release.
        tag="bir-overlay-checkpoint-"+finished.strftime("%Y%m%d")+"-"+str(run["id"])+"-"+str(run["run_attempt"])
        rel=api(root+"/releases/tags/"+tag,token=token,missing=True)
        if not rel:
            # Publication may straddle UTC midnight.
            tag="bir-overlay-checkpoint-"+(finished-timedelta(days=1)).strftime("%Y%m%d")+"-"+str(run["id"])+"-"+str(run["run_attempt"])
            rel=api(root+"/releases/tags/"+tag,token=token,missing=True)
        if not rel or rel.get("draft") or rel.get("tag_name")!=tag:raise RuntimeError("Published backup missing")
        assets=rel["assets"]
        names={"manifest.json","bir.krb","ads.krb","bridge.krb","shared.krb","layout.krb"}
        if set(a["name"] for a in assets)!=names or len(assets)!=len(names) or any(a.get("state")!="uploaded" or int(a["size"])<=0 for a in assets):raise RuntimeError("Incomplete checkpoint release")
        # The publication job already compared every downloaded ciphertext
        # byte. Verify the small manifest through its public release URL,
        # without re-reading the entire database or any private keys.
        m=next(a for a in assets if a["name"]=="manifest.json")
        url=m["browser_download_url"]
        expected="https://github.com/"+repo+"/releases/download/"+tag+"/manifest.json"
        if url!=expected:raise RuntimeError("Unexpected manifest URL")
        manifest=api(url)
        if manifest.get("version")!=1 or manifest.get("type")!="sparse-delta" or manifest.get("anchor_sha256")!=anchor_sha or any(manifest.get(k)!=cfg[k] for k in ("cut_id","epoch","schema_digest")):raise RuntimeError("Checkpoint identity differs")
        captured=stamp(manifest["captured_at"])
        if now-captured>timedelta(hours=36) or captured>now+timedelta(minutes=5):raise RuntimeError("Stale capture")
        by_name={a["name"]:a for a in assets}
        files=manifest["files"]
        if len(files)!=5 or {a["name"] for a in files}!=names-{"manifest.json"}:raise RuntimeError("Incomplete manifest")
        for a in files:
            actual=by_name[a["name"]]
            if a["bytes"]!=actual["size"] or not re.fullmatch(r"[0-9a-f]{64}",a["sha256"]):raise RuntimeError("Asset metadata differs")
            if actual.get("digest") and actual["digest"]!="sha256:"+a["sha256"]:raise RuntimeError("Asset digest differs")
        return {"run_id":run["id"],"tag":tag,"captured_at":manifest["captured_at"],"asset_count":5,"readback_step_verified":True}
    raise RuntimeError("No verified checkpoint publication")
