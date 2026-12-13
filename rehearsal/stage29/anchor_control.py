"""Read-only deployment inventory and same-run fallback for a failed final export."""
import json,os,sys
from . import writer_control as wc


def github():
    return "https://api.github.com/repos/"+wc.REPO


def legacy_inventory():
    token=os.environ["GH_TOKEN"]
    head=wc.request(github()+"/commits/main",token)["sha"]
    tree=wc.request(github()+"/git/trees/"+head+"?recursive=1",token)
    if tree.get("truncated",True):raise RuntimeError("Incomplete main inventory")
    found={v["path"]:v["sha"] for v in tree["tree"] if v["path"] in wc.FILES}
    if found!=wc.FILES:raise RuntimeError("Legacy writers have changed")
    return head


def clients(cfg,write=False):
    from .prepare_inactive_roles import BINDINGS
    from .runtime_entry import validate_config
    from rehearsal.stage28.d1_overlay_transport import D1Rest
    if validate_config(cfg)["bindings"]!=BINDINGS:raise RuntimeError("Unexpected databases")
    return {r:D1Rest(os.environ["CF_ACCOUNT_ID"],os.environ["CF_D1_API_TOKEN"],b["id"],
                     readonly=not write,expected_name=b["name"],allowed_ids={b["id"]})
            for r,b in BINDINGS.items() if r in ("baseline","shared")}


def anchor_failed(cfg):
    from .trial_session import Session
    from .runtime_entry import schema_metadata
    db=clients(cfg,write=True)
    s=Session(db["shared"],cfg["cut_id"],os.environ["GITHUB_RUN_ID"]+"-"+os.environ["GITHUB_RUN_ATTEMPT"])
    if s.holds("restored"):return
    if s.read()["phase"] not in ("sealed","unsealing","aborting"):
        raise RuntimeError("Backup cancellation is not permitted in this phase")
    if cfg["epoch"]!=1 or schema_metadata(db["baseline"])[1]!=cfg["schema_digest"]:
        raise RuntimeError("Wrong sealed source")
    def ready(snapshot):
        return bool(legacy_inventory()) and set(snapshot)==set(wc.JOBS)
    s.abort_before_admission(db["baseline"],ready)
    if not s.holds("restored"):raise RuntimeError("Legacy schedules not restored")
    print("PRE_ADMISSION_RESTORE_CONFIRMED")


def inspect():
    print("LEGACY_HEAD",legacy_inventory(),flush=True)
    ready=os.getenv("STAGE29_RUNTIME_ENABLED")=="1"
    configured=bool(os.getenv("STAGE29_CONFIG_JSON"))
    print("GITHUB_ROUTE",ready,configured,flush=True)
    # Only confirm availability; never fetch or display any secret values.
    for route in ("variables/STAGE29_RUNTIME_CONFIG","variables/STAGE29_RUNTIME_ENABLED"):
        try:
            wc.request(github()+"/actions/"+route,os.environ["GH_TOKEN"])
            print("VARIABLE_API",route,"readable")
        except RuntimeError as error:
            print("VARIABLE_API",route,str(error).split()[-1])
    if not ready or not configured:raise SystemExit("Candidate main workflow jobs would be skipped")


if __name__=="__main__":
    if os.getenv("GITHUB_REPOSITORY")!=wc.REPO:raise SystemExit("Unexpected repository")
    if sys.argv[1:]==["inspect"]:inspect()
    elif sys.argv[1:]==["anchor-failed"] and os.getenv("STAGE29_FINAL_ANCHOR")=="1":
        anchor_failed(json.loads(os.environ["CUT_CONFIG"]))
    else:raise SystemExit("Unsupported operation")
