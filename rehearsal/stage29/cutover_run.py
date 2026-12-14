"""Single-owner handoff between writer parking, encrypted anchor and recovery."""
import json,os,time
from datetime import datetime,timezone
from . import writer_control as writers,anchor_control as routes,baseline_freeze as seal
from .trial_session import Session,require
from .runtime_entry import ORIGINAL,schema_metadata
from .trial_capacity import before_parking
from .trial_meter import check_bir_batch
from . import grouped_return as gr
from .prepare_inactive_roles import BINDINGS,plan,verify
from .finalize_inactive_roles import finalize
from .trial_bundle import prepare_trial
from .daily_checkpoint import account_usage
from .sparse_checkpoint import load_anchor_manifest
from rehearsal.stage28.d1_overlay_transport import D1Rest

def usage():
    return account_usage(os.environ["CF_ACCOUNT_ID"],os.environ["CF_D1_ANALYTICS_TOKEN"])

def connections():
    return {role:D1Rest(os.environ["CF_ACCOUNT_ID"],os.environ["CF_D1_API_TOKEN"],b["id"],
            readonly=False,expected_name=b["name"],allowed_ids={b["id"]}) for role,b in BINDINGS.items()}

def ready(mode,cfg,states):
    values=routes.route_values()
    return (set(states)==set(writers.JOBS) and bool(routes.legacy_inventory()) and
            (values.get("STAGE29_RUNTIME_ENABLED","0")=="0" if mode=="legacy" else
             mode=="overlay" and values.get("STAGE29_RUNTIME_ENABLED")=="1" and
             json.loads(values["STAGE29_RUNTIME_CONFIG"])==cfg))

def check_recovery_routes():
    import httpx
    from . import worker_release as release,return_store as store
    from .ads_recovery import DEST
    account=os.environ["CF_ACCOUNT_ID"]
    require(all(writers.schedules(k)==v and writers.public(k) for k,v in writers.OLD.items()),
            "Legacy schedule or endpoint drift")
    target(writers.states())
    expected={name:(release.ROOT/name).read_bytes() for name in release.FILES}
    with httpx.Client(base_url=f"https://api.cloudflare.com/client/v4/accounts/{account}/workers/scripts/",
                      headers={"Authorization":"Bearer "+os.environ["CF_WORKERS_API_TOKEN"]},timeout=45) as c:
        for kind in release.KINDS:
            name,_=release.settings(c,kind,False)
            require(release.module_map(c.get(name))==expected,"Inactive Worker drift: "+kind)
    db=D1Rest(account,os.environ["CF_D1_API_TOKEN"],DEST,readonly=True,
              expected_name="bir-stage29-ads-recovery",allowed_ids={DEST})
    require({r["name"]:r["sql"] for r in db.query("SELECT name,sql FROM sqlite_schema WHERE name GLOB 'stage29_payload*'")}==store.DDL,
            "Return payload protection differs")
    from .trial_capacity import MAX_TRIAL_BYTES,LIMIT,MIN_REMAINING
    require(db._req("",None)["file_size"]+3*MAX_TRIAL_BYTES+10_000_000<LIMIT-MIN_REMAINING,
            "Recovery D1 has insufficient space")
    print("ROUTES_VERIFIED legacy schedules, GitHub inventory, native modules and bindings, recovery storage",flush=True)


def preflight(clients,owner):
    routes.inspect()
    check_recovery_routes()
    base=clients["baseline"]
    size=base._req("",None)["file_size"]
    daily=usage()
    cut=gr.new_cut(owner)
    cfg={"cut_id":cut}
    limit=gr.physical_limit(cfg)
    gr.check(size+32768,daily,cfg=cfg)
    before_parking(cut)
    meta,_=schema_metadata(base)
    check_bir_batch(base,meta,limit,grouped=True,cfg=cfg)
    require(seal.user_tables(base)==ORIGINAL,"Unexpected source")
    for role in sorted(set(BINDINGS)-{"baseline"}):
        _,schema=plan(meta,role)
        verify(clients[role],schema,role,meta)
    return Session(clients["shared"],cut,owner)

def night_trial():
    return os.getenv("STAGE29_OPERATION")=="night-trial"

def daytime():
    now=datetime.now(timezone.utc)
    if night_trial():
        # One user-authorized supervised exception, never a recurring night
        # schedule. Allow sufficient time before the 01:07 Minsk pass.
        require(now.date().isoformat()=="2026-12-14" and 20*60<=now.hour*60+now.minute<21*60+10,
                "Outside one-time night admission window")
    else:
        require(4*60<=now.hour*60+now.minute<19*60+30,"Outside Radar daytime trial window")

def dispatch_night_radar(s,cfg,digest):
    if not night_trial():return
    daytime()
    require(s.verify(cfg,digest,"trial") and ready("overlay",cfg,target(s.snapshot())),
            "Night scan route not verified")
    # The pre-parking forecast reserves this one extra complete Radar pass.
    # Dispatch the existing supported force input once; never retry a
    # potentially accepted dispatch. Normal observation verifies completion.
    writers.request(routes.github()+"/actions/workflows/radar.yml/dispatches",
                    os.environ["GH_TOKEN"],"POST",{"ref":"main","inputs":{"force":"true"}})
    print("NIGHT_RADAR_DISPATCH_ACCEPTED",flush=True)


def wait_for_writers(session,snapshot):
    # Called before session creation. No route changes while waiting.
    deadline=time.monotonic()+600
    target(snapshot)
    while True:
        daytime()
        require(time.monotonic()<deadline,"GitHub writers busy for ten minutes")
        if writers.idle():
            require(routes.legacy_inventory()==os.environ["GITHUB_SHA"],"main changed during admission")
            require(writers.states()==snapshot,"Workflow state changed during admission")
            before_parking(session.cut)
            daytime()
            if writers.idle():
                require(time.monotonic()<deadline,"Writer wait expired")
                return
        print("Waiting for a complete idle GitHub inventory; legacy writers remain enabled",flush=True)
        time.sleep(15)


def prepare(clients,owner):
    daytime()
    s=preflight(clients,owner)
    base=clients["baseline"]
    s.start(before_create=lambda snapshot:wait_for_writers(s,snapshot))
    try:
        if not s.park_legacy():
            for _ in range(12):
                time.sleep(5)
                if s.park_legacy():break
            require(s.holds("parked"),"Collectors still active")
        before_parking(s.cut)
        require(ready("legacy",None,s.snapshot()) and writers.parked(),"Lost legacy exclusion")
        s.move("parked","sealing")
        seal.install(base,ORIGINAL,seal=(s.cut,datetime.now(timezone.utc).isoformat()))
        cfg=finalize(clients,BINDINGS,s.cut,apply=True,session=s)["config"]
        prepare_trial(clients,cfg,usage(),lambda c:c==cfg and s.holds("sealing") and writers.parked())
        s.move("sealing","sealed")
        return cfg
    except Exception:
        if base.uncertain_write or s.db.uncertain_write:raise
        legacy=lambda snap:ready("legacy",None,snap)
        require(legacy(s.snapshot()),"Legacy route changed")
        if s.holds("sealing") and seal.SEAL in seal.user_tables(base):
            s.abort_before_admission(base,legacy)
        elif s.read()["phase"] in ("parking","parked","sealing"):
            s.abort_unsealed(base)
        raise

def target(snapshot):
    states=dict(snapshot)
    for job in ("bir-separate-storage-proof.yml","bir-cold-offload.yml","bir-lossless-migration.yml","optimize-new-d1.yml",
                "bir-backup.yml","bir-permanent-backup.yml","maintenance-recovery.yml"):
        states[job]="disabled_manually"
    for job in ("bir-history.yml","bir-detail-nightly.yml","radar.yml","price-alerts.yml"):
        require(states[job]=="active","Missing scheduled writer")
    return states

def admit(s,clients,cfg,anchor,digest):
    daytime()
    manifest,_=load_anchor_manifest(anchor,digest)
    require(manifest["config"]==cfg and manifest["initial_sequences"],"Wrong publication")
    states=target(s.snapshot())
    s.move("sealed","backed_up",digest)
    s.open_trial(clients,cfg,anchor,digest,usage(),states,ready)

def recover(s,clients,cfg,anchor,save):
    phase=s.read()["phase"]
    if phase=="restored":return
    legacy=lambda snap:ready("legacy",cfg,snap)
    if phase in ("sealed","unsealing","aborting"):
        s.abort_before_admission(clients["baseline"],legacy)
        return
    digest=s.read()["anchor"]
    require(load_anchor_manifest(anchor,digest)[0]["config"]==cfg,"Wrong rollback source")
    if phase in ("backed_up","opening") and s.gate.state()==(dict(mode="legacy",epoch=0,closed=1),[]):
        s.cancel_staging(clients,cfg,anchor,digest,legacy)
        return
    if phase in ("opening","trial","closing"):
        for attempt in range(5):
            if s.close_trial(cfg,digest,target(s.snapshot())):break
            time.sleep(5)
        require(s.holds("closed"),"Unresolved writer or proposal")
    if s.read()["phase"] in ("closed","retiring","retired","replaying"):
        s.replay(os.environ["CF_ACCOUNT_ID"],os.environ["CF_D1_API_TOKEN"],
                 os.environ["CF_D1_ANALYTICS_TOKEN"],anchor,save)
    s.restore(clients,cfg,anchor,usage(),ready)
    require(s.holds("restored"),"Incomplete legacy restoration")

def observe(s,clients,cfg,since):
    end=time.monotonic()+18*60
    while time.monotonic()<end:
        require(s.holds("trial"),"Trial ownership changed")
        gr.admission(clients["baseline"]._req("",None)["file_size"],usage(),cfg)
        ticks=clients["shared"].query("SELECT kind,state FROM stage29_tick_runs")
        require(not any(t["state"]=="failed" for t in ticks),"Cloudflare collection failed")
        passed=set()
        for job in ("radar.yml","bir-history.yml","price-alerts.yml"):
            runs=writers.gh(job+"/runs?branch=main&per_page=10")["workflow_runs"]
            for r in runs:
                if r["created_at"]<=since or r["status"]!="completed":continue
                require(r["conclusion"]=="success","GitHub workflow failed")
                jobs=writers.request(routes.github()+"/actions/runs/"+str(int(r["id"]))+"/jobs",os.environ["GH_TOKEN"])["jobs"]
                if any(j["name"].endswith("_overlay") and j["conclusion"]=="success" for j in jobs):
                    passed.add(job)
        if ({"radar.yml","bir-history.yml","price-alerts.yml"}<=passed and
            {t["kind"] for t in ticks if t["state"]=="completed"}=={"bir","bridge"} and
            not s.gate.state()[1] and not clients["ads"].query("SELECT ad_id FROM pending_proposals LIMIT 1") and
            clients["bir"].query("SELECT 1 FROM bir_scans WHERE status='ok' LIMIT 1") and
            clients["bridge"].query("SELECT 1 FROM kufar_import_scans WHERE status='ok' LIMIT 1")):
            return
        time.sleep(45)
    raise RuntimeError("Trial expired without complete native and GitHub evidence")

def confirm(s,clients,cfg,anchor,digest):
    import tempfile
    from pathlib import Path
    from .checkpoint_release import run
    from .trial_bundle import validate_trial
    from .trial_meter import for_cut
    require(s.verify(cfg,digest,"trial"),"Trial no longer active")
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/"config.json"
        path.write_text(json.dumps(cfg))
        os.environ["STAGE29_RUNTIME_CONFIG"]=str(path)
        run("publish",Path(tmp),trial=True)
    states=target(s.snapshot())
    require(writers.states()==states and ready("overlay",cfg,states),"Route drift")
    require(writers.park(states,lambda:s.verify(cfg,digest,"trial")),"Cannot isolate confirmation")
    require(s.gate.state()==(dict(mode="overlay",epoch=cfg["epoch"],closed=0),[]),"Active owner")
    require(not clients["ads"].query("SELECT ad_id FROM pending_proposals LIMIT 1"),"Pending proposals")
    require(not clients["shared"].query("SELECT kind FROM stage29_tick_runs WHERE state!='completed' LIMIT 1"),"Incomplete collection")
    meta,_=schema_metadata(clients["baseline"])
    validate_trial(clients,cfg,meta,for_cut(meta,cfg))
    gr.admission(clients["baseline"]._req("",None)["file_size"],usage(),cfg)
    require(writers.parked() and s.verify(cfg,digest,"trial"),"Confirmation lost exclusion")
    s.move("trial","confirmed")
    finish(s,clients,cfg,digest)

def finish(s,clients,cfg,digest):
    from .trial_meter import METER
    states=target(s.snapshot())
    for job in ("bir-backup.yml","bir-permanent-backup.yml","maintenance-recovery.yml"):
        states[job]="active"
    def valid(mode):
        return mode=="overlay" and s.verify(cfg,digest,"confirmed") and ready(mode,cfg,states)
    require(valid("overlay"),"Missing confirmed receipt")
    for role in ("ads","bridge","bir","shared"):
        db=clients[role]
        rows=db.query(f"SELECT confirmed FROM {METER}")
        require(len(rows)==(2 if role in ("ads","bridge") else 1),"Bad meter")
        if not all(r["confirmed"]==1 for r in rows):
            require(writers.parked() and valid("overlay") and not s.gate.state()[1],"Lost isolation")
            db.execute(f"UPDATE {METER} SET confirmed=1 WHERE confirmed=0")
            require(db.query(f"SELECT confirmed FROM {METER}")==[{"confirmed":1}]*len(rows),"Unconfirmed role")
    writers.resume(s.snapshot(),"overlay",valid,overlay_states=states)

def rescue_preparation(clients,owner):
    from .trial_session import schema,DDL
    db,base=clients["shared"],clients["baseline"]
    rows=schema(db)
    if not rows:return
    require(rows==[{"sql":DDL}],"Unexpected session schema")
    row,=db.query("SELECT owner,cut_id FROM stage29_session WHERE id=1")
    require(row["owner"]==owner and row["cut_id"].endswith("-"+owner),"Foreign session")
    s=Session(db,row["cut_id"],owner)
    state=s.read()
    phase=state["phase"]
    if phase in ("restored","confirmed"):return
    require(not state["anchor"] and not state["plan"] and
            s.gate.state()==({"mode":"legacy","epoch":0,"closed":1},[]),"Full recovery required")
    legacy=lambda snap:ready("legacy",None,snap)
    require(legacy(s.snapshot()),"Legacy inventory changed")
    if phase in ("parking","parked","aborting"):
        s.abort_unsealed(base)
    else:
        require(phase in ("sealing","sealed","unsealing"),"Not a preparation failure")
        # Never assume an interrupted seal request failed just because it is not visible yet.
        s.abort_before_admission(base,legacy)
    require(s.holds("restored"),"Preparation recovery incomplete")

def interrupted_session(clients,owner):
    from .trial_session import schema,DDL
    db=clients["shared"]
    rows=schema(db)
    if not rows:return None
    require(rows==[{"sql":DDL}],"Unexpected session schema")
    row,=db.query("SELECT cut_id,owner FROM stage29_session WHERE id=1")
    require(row["owner"]==owner and row["cut_id"].endswith("-"+owner),"Foreign session")
    session=Session(db,row["cut_id"],owner)
    state=session.read()
    if state["phase"]=="restored":return None
    if not state["anchor"]:
        rescue_preparation(clients,owner)
        return None
    return session


def main():
    import subprocess,sys,tempfile
    from pathlib import Path
    mode=sys.argv[1]
    require(os.environ["GITHUB_REPOSITORY"]==writers.REPO and os.environ["GITHUB_REF"]=="refs/heads/main",
            "Only installed main workflows can control the route")
    owner=os.environ["GITHUB_RUN_ID"]+"-"+os.environ["GITHUB_RUN_ATTEMPT"]
    clients=connections()
    if mode=="check":
        cut=preflight(clients,owner).cut
        # GitHub's status inventory can lag behind a just-completed job.
        # Never accept an incomplete inventory; allow only bounded read-only
        # retries. Actual preparation independently checks the same fence.
        deadline=time.monotonic()+90
        while not writers.idle():
            require(time.monotonic()<deadline,"Writer inventory not idle")
            print("Waiting for complete idle writer inventory; no changes",flush=True)
            time.sleep(10)
        require(routes.legacy_inventory()==os.environ["GITHUB_SHA"],"Main changed during check")
        require(routes.route_values().get("STAGE29_RUNTIME_ENABLED","0")=="0","Route changed during check")
        print("Read-only checks passed",cut)
        return
    fallback=mode=="completed-rescue"
    if fallback:
        require(os.environ["GITHUB_EVENT_NAME"]=="workflow_run","Invalid completion event")
        owner=os.environ["FAILED_OWNER"]
        mode="rescue"
    else:
        require(os.getenv("STAGE29_OPERATION") in ("reversible-trial","night-trial"),"Missing trial request")
    if mode=="prepare":
        cfg=prepare(clients,owner)
        with open(os.environ["GITHUB_OUTPUT"],"a") as f:print("config="+json.dumps(cfg,separators=(",",":")),file=f)
        return
    if mode=="rescue":
        s=interrupted_session(clients,owner)
        if s is None:return
        digest=s.read()["anchor"]
    else:
        cfg=json.loads(os.environ["CUT_CONFIG"])
        require(cfg["bindings"]==BINDINGS,"Unexpected bindings")
        s=Session(clients["shared"],cfg["cut_id"],owner)
        digest=os.environ.get("ANCHOR_DIGEST","")
    tag="bir-stage29-anchor-"+owner
    def release(*args):
        return subprocess.check_output(["gh","release",*args,"-R",writers.REPO],text=True)
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        anchor=root/"anchor"
        def save(evidence):
            name="bir-stage29-retirement-"+owner
            path=root/"receipt.json"
            path.write_text(json.dumps(evidence,sort_keys=True))
            try:release("create",name,"--target",os.environ["GITHUB_SHA"],"--draft","--latest=false",
                        "--title",name,"--notes","Interrupted operations and physical fences",str(path))
            except subprocess.CalledProcessError:release("view",name)
            release("download",name,"-p",path.name,"-D",str(root/"proof"))
            return json.loads((root/"proof"/path.name).read_text())
        if mode!="rescue":require(os.environ.get("ANCHOR_TAG")==tag,"Wrong release")
        release("download",tag,"-D",str(anchor))
        if mode=="rescue":
            cfg=load_anchor_manifest(anchor,digest)[0]["config"]
            require(cfg["bindings"]==BINDINGS and cfg["cut_id"]==s.cut,"Wrong recovery target")
            if s.holds("confirmed"):
                finish(s,clients,cfg,digest)
                return
            recover(s,clients,cfg,anchor,save)
            return
        require(mode=="trial" and s.holds("sealed"),"Unexpected trial operation")
        try:
            since=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            admit(s,clients,cfg,anchor,digest)
            dispatch_night_radar(s,cfg,digest)
            observe(s,clients,cfg,since)
            confirm(s,clients,cfg,anchor,digest)
        except Exception:
            if not s.holds("confirmed"):recover(s,clients,cfg,anchor,save)
            raise

if __name__=="__main__":main()
