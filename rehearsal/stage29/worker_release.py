"""Stage 29 Worker code release. Only parked native Workers, never the legacy pair."""
import hashlib,json,os,re
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
import httpx
from .prepare_inactive_roles import BINDINGS

ROOT=Path(__file__).resolve().parents[1]
ENTRY="stage29/deployment_entry.mjs"
SCHEDULE="stage29/native_schedule.mjs"
FILES=(ENTRY,SCHEDULE,"stage29/native_overlay.mjs","stage29/schedule_relay.mjs",
       "stage24/bir.mjs","stage24/bridge.mjs")
PRIOR="97de821cb214bb599f25bbbcd0d7c1d1000c77aa"
KINDS=("child","bir","bridge")


def check(ok,why):
    if not ok:raise RuntimeError(why)


def module_map(response):
    response.raise_for_status()
    message=BytesParser(policy=default).parsebytes(
        b"Content-Type: "+response.headers["Content-Type"].encode()+b"\r\n\r\n"+response.content)
    parts=list(message.iter_parts())
    result={p.get_param("name",header="content-disposition"):p.get_payload(decode=True) for p in parts}
    check(len(parts)==len(FILES) and set(result)==set(FILES),"Unexpected module inventory")
    return result


def settings(client,kind,enabled):
    check(kind in KINDS,"Invalid native target")
    name="bir-overlay-native-"+kind
    def get(suffix):
        r=client.get(name+suffix)
        r.raise_for_status()
        return r.json()["result"]
    sub=get("/subdomain")
    check(not sub["enabled"] and not sub["previews_enabled"] and not get("/schedules")["schedules"],
          "Worker must be externally parked")
    cfg=get("/settings")
    check(cfg["compatibility_date"]=="2026-12-01" and not cfg["compatibility_flags"],"Compatibility drift")
    items=cfg["bindings"]
    expected={"NATIVE_INTERNAL_TOKEN"}
    if kind!="child":expected.add(kind.upper()+"_SCAN_TOKEN")
    check({b["name"] for b in items if b["type"]=="secret_text"}==expected,"Missing secret binding")
    plain={b["name"]:b["text"] for b in items if b["type"]=="plain_text"}
    check(plain==dict(STAGE29_NATIVE_KIND=kind,STAGE29_NATIVE_ENABLED=str(int(enabled))),"Wrong activation state")
    dbs={b["name"]:b["id"] for b in items if b["type"]=="d1"}
    check(dbs=={("BASELINE" if k=="baseline" else k.upper()+"_DELTA"):v["id"] for k,v in BINDINGS.items()},
          "Physical binding drift")
    services=[(b["name"],b["service"],b.get("environment")) for b in items if b["type"]=="service"]
    check(services==([] if kind=="child" else [("NATIVE_CHILD","bir-overlay-native-child","production")]),
          "Wrong child binding")
    check(len(items)==len(plain)+len(dbs)+len(services)+len(expected),"Unexpected binding")
    return name,items


def stage_trial(session,clients,cfg,anchor,digest,enable):
    """Change native code only while both schedules and endpoints are parked."""
    from . import writer_control as writers, trial_meter
    from .runtime_entry import Runtime,schema_metadata
    from .sparse_checkpoint import load_anchor_manifest
    from .trial_bundle import native_entry,validate_trial
    check(type(enable) is bool and cfg["bindings"]==BINDINGS and clients["shared"] is session.db,
          "Unexpected native target")
    manifest,_=load_anchor_manifest(anchor,digest)
    check(manifest["config"]==cfg and manifest["initial_sequences"],"Wrong native anchor")
    phase=session.read()["phase"]
    check(phase in (("backed_up",) if enable else ("backed_up","opening","retired")),"Wrong phase")
    gate=dict(mode="overlay",epoch=cfg["epoch"],closed=1) if phase=="retired" else dict(
        mode="legacy",epoch=cfg["epoch"]-1,closed=1)
    account=os.environ["CF_ACCOUNT_ID"]
    check(re.fullmatch("[a-f0-9]{32}",account) and
          all(c.url.endswith("/accounts/"+account+"/d1/database/"+BINDINGS[r]["id"])
              and not c.uncertain_write for r,c in clients.items()),"Wrong account or unresolved D1 write")
    def exclusive():
        check(session.verify(cfg,digest,phase) and session.gate.state()==(gate,[]) and writers.parked(),
              "Lost deployment exclusion")
    exclusive()
    rt=Runtime(cfg,clients)
    meta,_=schema_metadata(rt.base)
    plans=trial_meter.for_cut(meta,cfg)
    if enable:validate_trial(clients,cfg,meta,plans)
    off={n:(ROOT/n).read_bytes() for n in FILES}
    on={**off,ENTRY:native_entry(cfg,meta,plans).encode()}
    variants={False:off,True:on}
    with httpx.Client(base_url=f"https://api.cloudflare.com/client/v4/accounts/{account}/workers/scripts/",
                      headers={"Authorization":"Bearer "+os.environ["CF_WORKERS_API_TOKEN"]},timeout=45) as c:
        def inspect(kind):
            name="bir-overlay-native-"+kind
            modules=module_map(c.get(name))
            check(modules==off or modules==on,"Unrecognized native version")
            active=modules==on
            return active,settings(c,kind,active)
        prior={kind:inspect(kind) for kind in KINDS}
        for kind in (KINDS if enable else reversed(KINDS)):
            exclusive()
            active,(name,items)=inspect(kind)
            check((active,(name,items))==prior[kind],"Concurrent native change")
            if active==enable:continue
            bindings=[{k:v for k,v in b.items() if k!="database_id"} for b in items if b["type"]!="secret_text"]
            for b in bindings:
                if b["name"]=="STAGE29_NATIVE_ENABLED":b["text"]=str(int(enable))
            metadata=dict(main_module=ENTRY,compatibility_date="2026-12-01",compatibility_flags=[],
                          keep_bindings=["secret_text"],bindings=bindings)
            files={"metadata":(None,json.dumps(metadata),"application/json")}
            files.update({n:(n,b,"application/javascript+module") for n,b in variants[enable].items()})
            response=c.put(name,files=files)
            check(response.is_success and response.json().get("success"),"Native upload unconfirmed")
            check(inspect(kind)[0]==enable,"Native readback failed")
        exclusive()
        check(all(inspect(k)[0]==enable for k in KINDS),"Incomplete native deployment")
    return True


def release_inactive():
    account=os.environ["CF_ACCOUNT_ID"]
    check(re.fullmatch("[a-f0-9]{32}",account),"Wrong account")
    modules={n:(ROOT/n).read_bytes() for n in FILES}
    with httpx.Client(base_url=f"https://api.cloudflare.com/client/v4/accounts/{account}/workers/scripts/",
                      headers={"Authorization":"Bearer "+os.environ["CF_WORKERS_API_TOKEN"]},timeout=45) as c:
        prior={}
        for kind in KINDS:
            name,_=settings(c,kind,False)
            current=module_map(c.get(name))
            for n,raw in current.items():
                if raw==modules[n]:continue
                sha=hashlib.sha1(f"blob {len(raw)}\0".encode()+raw).hexdigest()
                check((n==SCHEDULE and sha==PRIOR) or (n=="stage29/native_overlay.mjs" and sha=="8613f80766b6a389598129cf544dd0048c47be5b"),"Unrecognized active module "+n+" "+sha)
            prior[name]=current
        for kind in KINDS:
            name,items=settings(c,kind,False)
            check(module_map(c.get(name))==prior[name],"Concurrent Worker change")
            if prior[name]!=modules:
                meta=dict(main_module=ENTRY,compatibility_date="2026-12-01",compatibility_flags=[],
                          keep_bindings=["secret_text"],bindings=[
                            {k:v for k,v in item.items() if k!="database_id"} for item in items
                            if item["type"]!="secret_text"])
                files={"metadata":(None,json.dumps(meta),"application/json")}
                files.update({n:(n,b,"application/javascript+module") for n,b in modules.items()})
                reply=c.put(name,files=files)
                if not reply.is_success or not reply.json().get("success"):
                    raise RuntimeError(f"Upload failed {reply.status_code}: "+str([x.get("code") for x in reply.json().get("errors",[])]))
            settings(c,kind,False)
            check(module_map(c.get(name))==modules,"Worker readback mismatch")
            print("PARKED_CODE_VERIFIED",kind,"updated",prior[name]!=modules,flush=True)


if __name__=="__main__":
    check(os.environ.get("GITHUB_REPOSITORY")=="antonina-katlinskaya/kufar-radar" and
          (os.environ.get("GITHUB_REF")=="refs/heads/rehearsal/stage29-readiness" or
           (os.environ.get("GITHUB_REF")=="refs/heads/main" and os.getenv("GITHUB_EVENT_NAME")=="push" and
            os.getenv("GITHUB_WORKFLOW_REF")=="antonina-katlinskaya/kufar-radar/.github/workflows/stage29-parked-diagnostics.yml@refs/heads/main")),
          "Wrong staging branch")
    release_inactive()
