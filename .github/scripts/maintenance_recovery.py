"""Recover missed maintenance after trusted source collections, without modifying source data."""
import os, json, subprocess, sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

CONFIG=json.loads(Path(__file__).with_name("maintenance-recovery.json").read_text())
MINSK=ZoneInfo("Europe/Minsk")
ACTIVE={"queued","in_progress","pending","waiting","requested"}
GRACE=timedelta(minutes=45)
RETRY=timedelta(hours=1)

def stamp(s):
    return datetime.fromisoformat(s.replace("Z","+00:00"))

def due_at(now,hour,minute):
    local=now.astimezone(MINSK)
    hourly=hour=="hourly"
    due=local.replace(hour=local.hour if hourly else hour,minute=minute,second=0,microsecond=0)
    # Only the last due slot matters; never replay a backlog of hourly writes.
    while local<due+GRACE:due-=timedelta(hours=1) if hourly else timedelta(days=1)
    return due.astimezone(timezone.utc)

def plan(now,runs,success,due,dependency=None,blocked=False):
    if any(r["status"] in ACTIVE for r in runs):return "active"
    if success and stamp(success["updated_at"])>=due:
        # A dependent action must cover the most recent verified prerequisite.
        if dependency is None or stamp(success["created_at"])>=stamp(dependency["updated_at"]):
            return "fresh"
    if blocked:return "collector_active"
    if any(r["status"]=="completed" and r["conclusion"] not in ("success","skipped","cancelled") and now-stamp(r["updated_at"])<RETRY for r in runs):
        return "retry_cooldown"
    return "dispatch"

def api(path):
    return json.loads(subprocess.check_output(["gh","api",path],text=True))

def runlist(repo,file):
    return api(f"repos/{repo}/actions/workflows/{file}/runs?branch=main&per_page=20")["workflow_runs"]

def successful(repo,runs,job):
    # A successful workflow with skipped business job is not a successful backup.
    for r in runs:
        if r["status"]!="completed" or r["conclusion"]!="success":continue
        jobs=api(f"repos/{repo}/actions/runs/{r['id']}/jobs?per_page=100")["jobs"]
        if any(j["name"]==job and j["conclusion"]=="success" for j in jobs):return r
    return None

def self_test():
    now=datetime(2026,12,10,10,tzinfo=timezone.utc)
    assert due_at(now,3,5)==datetime(2026,12,10,0,5,tzinfo=timezone.utc)
    assert due_at(datetime(2026,12,10,0,15,tzinfo=timezone.utc),3,5)==datetime(2026,12,9,0,5,tzinfo=timezone.utc)
    assert due_at(now,'hourly',25)==datetime(2026,12,10,8,25,tzinfo=timezone.utc)
    assert due_at(datetime(2026,12,10,10,10,tzinfo=timezone.utc),'hourly',25)==datetime(2026,12,10,9,25,tzinfo=timezone.utc)
    due=due_at(now,3,5)
    def run(status="completed",conclusion="success",t="2026-12-10T09:00:00Z"):
        return {"status":status,"conclusion":conclusion,"created_at":t,"updated_at":t}
    assert plan(now,[],None,due)=="dispatch"
    assert plan(now,[run("queued",None)],None,due)=="active"
    assert plan(now,[run()],run(),due)=="fresh"
    assert plan(now,[run()],None,due)=="dispatch" # skipped job cannot count as success
    assert plan(now,[],run(t="2026-12-09T22:00:00Z"),due)=="dispatch"
    assert plan(now,[],None,due,blocked=True)=="collector_active"
    assert plan(now,[run(conclusion="failure",t="2026-12-10T09:45:00Z")],None,due)=="retry_cooldown"
    assert plan(now,[],run(),due,run(t="2026-12-10T09:30:00Z"))=="dispatch"
    print("Recovery decision tests: 10 passed",flush=True)

def main():
    self_test()
    repo=os.environ["GITHUB_REPOSITORY"]
    if repo!=CONFIG["repo"] or os.environ["GITHUB_REF"]!="refs/heads/main":
        raise RuntimeError("Restricted to configured production main")
    event=os.getenv("GITHUB_EVENT_NAME")
    if event=="workflow_run":
        origin=json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["workflow_run"]
        if origin["head_branch"]!="main" or origin["head_repository"]["full_name"]!=repo or origin["conclusion"]!="success" or origin["name"] not in CONFIG["sources"]:
            raise RuntimeError("Unexpected upstream source")
    now=datetime.now(timezone.utc)
    report=[];known={};errors=[]
    for target in CONFIG["targets"]:
        file,job,hour,minute,*options=target
        prereq=options[0] if options else None
        blocker=options[1] if len(options)>1 else None
        try:
            runs=runlist(repo,file);success=successful(repo,runs,job)
            due=due_at(now,hour,minute)
            dep=known.get(prereq) if prereq else None
            if prereq and (not dep or now-stamp(dep["updated_at"])>timedelta(hours=30)):
                action="prerequisite_not_fresh"
            else:
                # Chained backup readers follow the newest source backup.
                # Bounded migrations need recent backup, but need not repeat
                # merely because a new backup was created.
                exact_dependency=dep if file in ("verify-backup.yml","bir-permanent-backup.yml","bir-backup-readback-audit.yml") else None
                blocked=bool(blocker and any(r["status"] in ACTIVE for r in runlist(repo,blocker)))
                action=plan(now,runs,success,due,exact_dependency,blocked)
            result={"file":file,"action":action,"due_utc":due.isoformat(),"last_verified":success["id"] if success else None,"verified_at":success["updated_at"] if success else None}
            if action=="dispatch":
                subprocess.check_call(["gh","api","--method","POST",f"repos/{repo}/actions/workflows/{file}/dispatches","-f","ref=main"])
                result["action"]="dispatch_accepted"
            known[file]=success
            report.append(result)
            print(json.dumps(result),flush=True)
        except Exception as e:
            errors.append(file)
            print(json.dumps({"file":file,"action":"error","type":type(e).__name__}),flush=True)
    print(json.dumps({"recovery_verified":not errors,"checked":len(report),"dispatched":sum(r["action"]=="dispatch_accepted" for r in report),"errors":errors,"source_writes":0}),flush=True)
    if errors:raise SystemExit(1)

if __name__=="__main__":main()
