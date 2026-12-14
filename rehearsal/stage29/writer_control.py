"""External scheduling fence. Requires a durable D1 gate and verified route configuration."""
import json, os, urllib.request, urllib.error, re
from pathlib import Path

REPO = "antonina-katlinskaya/kufar-radar"
OLD = {"bir-history-residential": ["*/15 * * * *"], "kufar-bir-bridge": ["2,17,32,47 * * * *"]}
NEW = {"bir-overlay-native-bir": OLD["bir-history-residential"],
       "bir-overlay-native-bridge": OLD["kufar-bir-bridge"]}
CHILD = "bir-overlay-native-child"
WORKERS = [*OLD, *NEW, CHILD]
FILES = json.loads(Path(__file__).with_name("cutover_workflow_inventory.json").read_text())["files"]
JOBS = sorted(Path(p).name for p in FILES if p.endswith(".yml") and
              Path(p).name not in {"storage-watchdog.yml", "bir-backup-readback-audit.yml"})


def request(url, token, method="GET", body=None):
    if not token: raise RuntimeError("Missing control credential")
    req = urllib.request.Request(url, method=method, headers={
        "Authorization":"Bearer "+token, "Content-Type":"application/json",
        "User-Agent":"stage29-schedule-control"}, data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {url} HTTP {e.code}") from None


def gh(path, method="GET"):
    return request("https://api.github.com/repos/"+REPO+"/actions/workflows/"+path,
                   os.environ["GH_TOKEN"], method)


def schedules(worker, desired=None):
    if worker not in WORKERS: raise ValueError("Unknown worker")
    account = os.environ["CF_ACCOUNT_ID"]
    if not re.fullmatch("[a-f0-9]{32}",account): raise ValueError("Invalid account")
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/workers/scripts/{worker}/schedules"
    token = os.environ["CF_WORKERS_API_TOKEN"]
    if desired is not None:
        if desired not in ([], {**OLD,**NEW}.get(worker,[])): raise ValueError("Invalid cron")
        if not request(url,token,"PUT",[{"cron":v} for v in desired])["success"]:
            raise RuntimeError("Schedule update rejected")
    data = request(url,token)
    if not data["success"]: raise RuntimeError("Schedule read failed")
    actual = [r["cron"] for r in data["result"]["schedules"]]
    if desired is not None and actual!=desired: raise RuntimeError("Schedule readback mismatch")
    return actual


def public(worker, desired=None):
    if worker not in WORKERS or (worker==CHILD and desired is True):
        raise ValueError("Unsafe public target")
    account = os.environ["CF_ACCOUNT_ID"]
    if not re.fullmatch("[a-f0-9]{32}",account): raise ValueError("Invalid account")
    url = f"https://api.cloudflare.com/client/v4/accounts/{account}/workers/scripts/{worker}/subdomain"
    token = os.environ["CF_WORKERS_API_TOKEN"]
    if desired is not None:
        if type(desired) is not bool: raise ValueError("Invalid endpoint switch")
        result = request(url,token,"POST",{"enabled":desired,"previews_enabled":False})
        if not result["success"]: raise RuntimeError("Public endpoint switch failed")
    result = request(url,token)
    if not result["success"] or result["result"]["previews_enabled"] is not False:
        raise RuntimeError("Unverified preview exclusion")
    actual = result["result"]["enabled"]
    if type(actual) is not bool or (desired is not None and actual!=desired):
        raise RuntimeError("Public endpoint readback mismatch")
    return actual


def states():
    result = {}
    for job in JOBS:
        data = gh(job)
        if data["path"]!=".github/workflows/"+job or data["state"] not in ("active","disabled_manually"):
            raise RuntimeError("Unknown writer state "+job)
        result[job] = data["state"]
    return result


def live_run(run):
    # Search indexes can lag. Only an authoritative terminal result for the
    # same attempt, with no unfinished jobs, can clear a listed writer.
    rid=int(run["id"])
    url="https://api.github.com/repos/"+REPO+"/actions/runs/"+str(rid)
    token=os.environ["GH_TOKEN"]
    current=request(url,token)
    print("WRITER_DETAIL",rid,run["path"],run.get("created_at"),current.get("event"),
          current["status"],current.get("conclusion"),current.get("run_attempt"),flush=True)
    if (current["id"]!=rid or current["path"]!=run["path"] or
        current["workflow_id"]!=run["workflow_id"] or current["head_sha"]!=run["head_sha"] or
        current.get("run_attempt")!=run.get("run_attempt") or
        current["status"]!="completed" or not current.get("conclusion")):return True
    jobs=request(url+"/jobs?per_page=100",token)
    return (len(jobs["jobs"])!=jobs["total_count"] or
            any(j["status"]!="completed" for j in jobs["jobs"]))


def idle():
    paths={".github/workflows/"+job for job in JOBS}
    busy=False
    for status in ("in_progress","queued","waiting","pending","requested"):
        suffix="/runs?per_page=100&status="+status
        data=request("https://api.github.com/repos/"+REPO+"/actions"+suffix,os.environ["GH_TOKEN"])
        runs=data["workflow_runs"]
        for run in runs:
            path=run.get("path")
            if path and path.split("@")[0] in paths:
                if live_run(run):busy=True
        if len(runs)<100 and data["total_count"]==len(runs) and all(r.get("path") for r in runs):
            continue
        # An incomplete repository listing cannot prove exclusion. Require a
        # complete, empty response for this status from every pinned workflow.
        print("WRITER_INVENTORY",status,data["total_count"],len(runs),flush=True)
        for job in JOBS:
            scoped=gh(job+suffix)
            if scoped["total_count"]!=0 or scoped["workflow_runs"]:
                print("WRITER_BLOCKED",job,status,scoped["total_count"],
                      [x["id"] for x in scoped["workflow_runs"][:3]],flush=True)
                return False
    return not busy


def park(snapshot, check_lease):
    # Caller persists snapshot before first mutation. Re-entry accepts partial stops.
    if set(snapshot)!=set(JOBS) or set(snapshot.values())-{"active","disabled_manually"}:
        raise ValueError("Incomplete writer snapshot")
    for job,state in states().items():
        if state=="active":
            if snapshot[job]!=state or check_lease() is not True: raise RuntimeError("Writer drift")
            gh(job+"/disable","PUT")
    for worker in WORKERS:
        current = schedules(worker)
        if current:
            if current!={**OLD,**NEW}.get(worker) or check_lease() is not True:
                raise RuntimeError("Control lease or schedule drift")
            schedules(worker,[])
    for worker in WORKERS:
        if public(worker):
            if worker==CHILD or check_lease() is not True: raise RuntimeError("HTTP exclusion failed")
            public(worker,False)
    return parked()


def parked():
    return (all(v=="disabled_manually" for v in states().values())
            and all(not schedules(k) and not public(k) for k in WORKERS) and idle())


def resume(snapshot, mode, validate_route, *, overlay_states=None):
    if mode not in ("legacy","overlay") or set(snapshot)!=set(JOBS):
        raise ValueError("Unknown route")
    desired = OLD if mode=="legacy" else NEW
    if mode=="overlay":
        if not overlay_states or set(overlay_states)!=set(JOBS):
            raise RuntimeError("Explicit migrated workflow inventory required")
        for job in ("bir-separate-storage-proof.yml","bir-cold-offload.yml","bir-lossless-migration.yml","optimize-new-d1.yml"):
            if overlay_states[job]!="disabled_manually": raise RuntimeError("Legacy writer not excluded")
        snapshot=overlay_states
    if set(snapshot.values())-{"active","disabled_manually"}: raise ValueError("Invalid target state")
    if any(schedules(k) or public(k) for k in WORKERS if k not in desired):
        raise RuntimeError("Conflicting schedule")
    for worker,cron in desired.items():
        if validate_route(mode) is not True: raise RuntimeError("Route not verified")
        if not public(worker): public(worker,True)
        if validate_route(mode) is not True: raise RuntimeError("Route changed")
        if schedules(worker)!=cron: schedules(worker,cron)
    for job,state in states().items():
        if snapshot[job]=="active" and state!="active":
            if validate_route(mode) is not True: raise RuntimeError("Route not verified")
            gh(job+"/enable","PUT")
    if any(not public(k) or schedules(k)!=v for k,v in desired.items()):
        raise RuntimeError("Incomplete worker restore")
    if states()!=snapshot: raise RuntimeError("Workflow readback mismatch")


if __name__=="__main__":
    if os.environ.get("GITHUB_REPOSITORY")!=REPO: raise RuntimeError("Wrong repository")
    print("HTTP_EXPOSURE",{k:public(k) for k in WORKERS},flush=True)
