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


def variables_token():
    token=os.getenv("STAGE29_VARIABLES_TOKEN")
    if not token:raise RuntimeError("No repository Variables credential")
    return token


def route_values():
    url=github()+"/actions/variables?per_page=100"
    result=wc.request(url,variables_token())
    if result["total_count"]!=len(result["variables"]):raise RuntimeError("Incomplete variable inventory")
    return {x["name"]:x["value"] for x in result["variables"]
            if x["name"] in ("STAGE29_RUNTIME_CONFIG","STAGE29_RUNTIME_ENABLED")}


def set_route(session,cfg,anchor,enable):
    from .runtime_entry import validate_config
    from .prepare_inactive_roles import BINDINGS
    if type(enable)!=bool or validate_config(cfg)["bindings"]!=BINDINGS:
        raise RuntimeError("Unexpected route")
    phase="backed_up" if enable else session.read()["phase"]
    if not enable and phase!="verified":
        if phase not in ("backed_up","opening") or session.gate.state()!=({"mode":"legacy","epoch":0,"closed":1},[]):
            raise RuntimeError("Cannot cancel an admitted route")
    if not session.verify(cfg,anchor,phase) or not wc.parked():
        raise RuntimeError("Missing exclusive deployment window")
    config="STAGE29_RUNTIME_CONFIG"
    flag="STAGE29_RUNTIME_ENABLED"
    value=json.dumps(cfg,sort_keys=True,separators=(",",":"))
    original=route_values()
    if original.get(config,value)!=value or original.get(flag,"0") not in ("0","1"):
        raise RuntimeError("Refuse to replace unrelated route settings")
    if original.get(flag)=="1" and original.get(config)!=value:
        raise RuntimeError("Unknown active route")
    def put(key,val):
        if not session.verify(cfg,anchor,phase) or route_values()!=original:
            raise RuntimeError("Route ownership changed")
        if original.get(key)==val:return
        url=github()+"/actions/variables"
        exists=key in original
        wc.request(url+"/"+key if exists else url,variables_token(),
                   "PATCH" if exists else "POST",dict(name=key,value=val))
        original[key]=val
        if route_values()!=original:raise RuntimeError("Variable readback mismatch")
    if enable:put(config,value)
    put(flag,"1" if enable else "0")


def inspect():
    print("LEGACY_HEAD",legacy_inventory(),flush=True)
    current=route_values()
    if current.get("STAGE29_RUNTIME_ENABLED","0")!="0" or current.get("STAGE29_RUNTIME_CONFIG"):
        raise RuntimeError("Unexpected pre-existing route")
    print("VARIABLE_INVENTORY_OK no activation or secret values printed")


if __name__=="__main__":
    if os.getenv("GITHUB_REPOSITORY")!=wc.REPO:raise SystemExit("Unexpected repository")
    if sys.argv[1:]==["inspect"]:inspect()
    elif sys.argv[1:]==["anchor-failed"] and os.getenv("STAGE29_FINAL_ANCHOR")=="1":
        anchor_failed(json.loads(os.environ["CUT_CONFIG"]))
    else:raise SystemExit("Unsupported operation")
