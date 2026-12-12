"""External scheduling fence. Requires a durable D1 gate and separate HTTP exclusion."""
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


def states():
    result = {}
    for job in JOBS:
        data = gh(job)
        if data["path"]!=".github/workflows/"+job or data["state"] not in ("active","disabled_manually"):
            raise RuntimeError("Unknown writer state "+job)
        result[job] = data["state"]
    return result


def idle():
    for job in JOBS:
        if gh(job+"/runs?exclude_pull_requests=true&per_page=1&status=in_progress")["total_count"]:
            return False
        for status in ("queued","waiting","pending","requested"):
            if gh(job+"/runs?per_page=1&status="+status)["total_count"]: return False
    return True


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
    return parked()


def parked():
    return (all(v=="disabled_manually" for v in states().values())
            and all(not schedules(k) for k in WORKERS) and idle())


def resume(snapshot, mode, validate_route):
    if mode not in ("legacy","overlay") or set(snapshot)!=set(JOBS):
        raise ValueError("Unknown route")
    desired = OLD if mode=="legacy" else NEW
    if any(schedules(k) for k in WORKERS if k not in desired):
        raise RuntimeError("Conflicting schedule")
    for worker,cron in desired.items():
        if validate_route(mode) is not True: raise RuntimeError("Route not verified")
        if schedules(worker)!=cron: schedules(worker,cron)
    for job,state in states().items():
        if snapshot[job]=="active" and state!="active":
            if validate_route(mode) is not True: raise RuntimeError("Route not verified")
            gh(job+"/enable","PUT")
    if states()!=snapshot: raise RuntimeError("Workflow readback mismatch")


if __name__=="__main__":
    if os.environ.get("GITHUB_REPOSITORY")!=REPO: raise RuntimeError("Wrong repository")
    print("WRITER_STATES",states(),flush=True)
    # Confirm edit scope with an empty-to-empty PUT on the unscheduled child only.
    if schedules(CHILD): raise RuntimeError("Unexpected child schedule")
    schedules(CHILD,[])
    print("CHILD_EMPTY_PUT_OK",flush=True)
