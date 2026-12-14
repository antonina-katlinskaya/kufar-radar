"""Exercise the production rescue state machine offline with forced post-commit interruption."""
import collections,json,os,sys,tempfile,contextlib
from pathlib import Path
from unittest.mock import patch
from datetime import datetime,timezone
import pysqlite3 as sqlite
from rehearsal.stage28 import d1_overlay_transport as transport
from rehearsal.stage28.overlay_runtime import LocalDB,values_sql
from rehearsal.stage27.envelope import sha
from . import cutover_run as run,trial_session as ts,grouped_return as gr,writer_control as writers
from . import daily_checkpoint,recovery_journal,return_snapshot,worker_release,anchor_control
from .runtime_entry import ORIGINAL,SCHEMA_SQL,schema_metadata,digest
from .ads_recovery import read_group,fingerprint,DEST,ADS,EVENTS,check
from .prepare_inactive_roles import BINDINGS,prepare
from .sparse_checkpoint import write_anchor,write_asset
from .return_store import recover_offline
from cryptography.hazmat.primitives.asymmetric import rsa
from rehearsal.stage27.envelope import b64

def fetch(path):
    a=os.environ["CF_ACCOUNT_ID"]
    usage=daily_checkpoint.account_usage(a,os.environ["CF_D1_ANALYTICS_TOKEN"])
    check(usage["read"]<3700000,"Read reserve")
    def source(id,name):
        return transport.D1Rest(a,os.environ["CF_D1_API_TOKEN"],id,readonly=True,expected_name=name,allowed_ids={id})
    base=source(**BINDINGS["baseline"])
    data=read_group(source(DEST,"bir-stage29-ads-recovery"))
    check(fingerprint(data)[0]=="135a22a707e84a7492e0f6309dd80d76f3078cf7f6868fa9c5bd4cfc5886bea8","Sample drift")
    path.write_text(json.dumps([base.query(SCHEMA_SQL),data]))
    path.chmod(0o600)

class Interrupted(Exception):pass

def exercise(path,root,stack):
    check(not any(os.getenv(n) for n in ("CF_D1_API_TOKEN","CF_WORKERS_API_TOKEN","GH_TOKEN")),"Offline only")
    schema,data=json.loads(path.read_text())
    path.unlink()
    ids={b["id"]:r for r,b in BINDINGS.items()}
    ids[DEST]="journal"
    paths={r:root/(r+".sqlite") for r in ids.values()}
    dbs={r:stack.enter_context(contextlib.closing(sqlite.connect(str(p)))) for r,p in paths.items()}
    state=dict(parked=False,route="overlay",resumed=0,interrupt=True)
    class DB(LocalDB):
        def __init__(self,a,t,id,*,readonly,expected_name,allowed_ids):
            check(id in allowed_ids and id in ids,"Wrong mock binding")
            self.role=ids[id]
            super().__init__(dbs[self.role])
            self.url="local/database/"+id
            self.readonly=readonly
            self.uncertain_write=False
            self.metrics=collections.Counter()
        def _req(self,suffix,body):
            check(suffix=="" and body is None,"Unexpected external request")
            return dict(file_size=paths[self.role].stat().st_size)
        def batch(self,stmts):
            check(not self.readonly,"Read-only mutation")
            self.c.execute("BEGIN IMMEDIATE")
            super().batch(stmts)
            if self.role=="baseline" and state["interrupt"] and any('INSERT INTO "kufar_ads_live"' in q for q,_ in stmts):
                state["interrupt"]=False
                raise Interrupted()
    clients={r:DB(None,None,b["id"],readonly=False,expected_name=b["name"],allowed_ids={b["id"]}) for r,b in BINDINGS.items()}
    base=clients["baseline"];shared=clients["shared"]
    for typ in ("table","index","trigger"):
        for row in schema:
            if row["type"]==typ and row["tbl_name"] in ORIGINAL:base.execute(row["sql"])
    for t in ("bir_events",EVENTS,"kufar_price_alert_queue"):
        base.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",[t,0])
    prepare(clients)
    meta,_=schema_metadata(base)
    owner="123456-1";cut=f"trial-{gr.PHYSICAL}-payload-groups-{owner}"
    run.seal.install(base,ORIGINAL,seal=(cut,"2026-12-14T16:00:00Z"))
    cfg=run.finalize(clients,BINDINGS,cut,apply=True)["config"]
    for r,stmts in gr.plans(meta).items():clients[r].batch(stmts)
    key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
    pub=key.public_key().public_numbers()
    recipients=[dict(id="fixture",n=b64(pub.n.to_bytes(384,"big")),e=b64(pub.e.to_bytes(3,"big")))]
    anchor=root/"anchor"
    write_anchor(paths["baseline"],{},[],cfg,recipients,anchor)
    h=sha((anchor/"manifest.json").read_bytes())
    snapshot={j:"active" for j in writers.JOBS}
    shared.batch([(ts.DDL,[]),("INSERT INTO stage29_session VALUES(1,?,?,'opening',?,?,'')",[cut,owner,json.dumps(snapshot),h])])
    s=ts.Session(shared,cut,owner)
    s.admit_once(1);s.move("opening","trial")
    s.gate.enter("bridge:interrupted","overlay",1)
    for t in (ADS,EVENTS):
        cols=meta[t]["cols"]
        clients["ads"].batch([(values_sql(t,cols),[row[k] for k in cols]) for row in data[t]])
    clients["ads"].execute("UPDATE sqlite_sequence SET seq=? WHERE name=? AND seq<=?",[data["seq"],EVENTS,data["seq"]])
    clients["bir"].batch([("INSERT INTO bir_scans(scan_id,house,checked_at,status) VALUES(?,'fixture','2026-12-14','ok')",[str(i)]) for i in range(30)])
    clients["shared"].batch([("INSERT INTO service_state VALUES(?,'value','2026-12-14')",[str(i)]) for i in range(8)])
    clients["bridge"].batch([("INSERT INTO kufar_import_scans(scan_id,observed_at,profile_id,status) VALUES(?,'2026-12-14','1','ok')",[str(i)]) for i in range(103)])
    clients["bridge"].batch([("INSERT INTO kufar_match_proposals(ad_id,level,candidate_count,address_count,computed_at) VALUES(?,'NONE',0,0,'2026-12-14')",[str(i)]) for i in range(85)])
    clients["bridge"].batch([("INSERT INTO kufar_price_alert_queue(ad_id,bir_id,kufar_eur,bir_eur,message,created_at,status) VALUES(?,'b',1,2,'fixture','2026-12-14',?)",[str(i),v]) for i,v in enumerate(("sent","pending"))])
    def park(jobs,lease):
        check(lease(),"Lost lease")
        state["parked"]=True
        return True
    def route(session,cfg,digest,enable):
        check(not enable and state["parked"] and session.holds("verified"),"Premature routing")
        state["route"]="legacy"
    def resume(jobs,mode,safe):
        check(safe(mode) and jobs==snapshot and state["parked"],"Premature resume")
        state.update(resumed=state["resumed"]+1,parked=False)
    def save(packet,plan):
        raw=json.dumps(packet,ensure_ascii=False).encode()
        asset=write_asset(root,"return-data.krb",raw,dict(kind="return-data",plan=plan,file_sha256=sha(raw)),recipients)
        restored=recover_offline((root/"return-data.krb").read_bytes(),asset["sha256"],key,plan)
        check(set(restored)==ORIGINAL and restored[ADS]["rows"]==data[ADS],"Offline reconstruction mismatch")
    def usage(*args):
        return dict(date=datetime.now(timezone.utc).date().isoformat(),read=3500000,write=68000)
    stack.enter_context(patch.dict(os.environ,dict(CF_ACCOUNT_ID="local",CF_D1_API_TOKEN="local",CF_D1_ANALYTICS_TOKEN="local")))
    for obj,name,val in [(transport,"D1Rest",DB),(recovery_journal,"D1Rest",DB),(run,"usage",usage),(daily_checkpoint,"account_usage",usage),
        (writers,"park",park),(writers,"parked",lambda:state["parked"]),(writers,"resume",resume),(anchor_control,"set_route",route),
        (run,"ready",lambda mode,cfg,jobs:state["route"]==mode and jobs==snapshot),
        (worker_release,"stage_trial",lambda *a:state["parked"] and a[-1] is False),(return_snapshot,"save",save)]:
        stack.enter_context(patch.object(obj,name,val))
    def evidence(obj):
        (root/"receipt.json").write_text(json.dumps(obj))
        return json.loads((root/"receipt.json").read_text())
    try:run.recover(s,clients,cfg,anchor,evidence)
    except Interrupted:pass
    else:raise RuntimeError("Interruption not reached")
    check(s.holds("replaying") and state["parked"] and not state["resumed"] and run.seal.verify(base,ORIGINAL),"Unsealed on interruption")
    check(0<base.query("SELECT COUNT(*) n FROM kufar_ads_live")[0]["n"]<214,"Not a partial replay")
    print("PARTIAL_COMMIT_FENCED",flush=True)
    recovered=run.interrupted_session(clients,owner)
    run.recover(recovered,clients,cfg,anchor,evidence)
    check(recovered.holds("restored") and state["resumed"]==1 and not state["parked"],"Resume failed")
    check(s.gate.state()==(dict(mode="overlay",epoch=1,closed=1),[]),"Open gate")
    check(sum(base.query('SELECT COUNT(*) n FROM "' + t + '"')[0]["n"] for t in ORIGINAL)==656,"Incomplete replay")
    check([v["status"] for v in base.query("SELECT status FROM kufar_price_alert_queue ORDER BY id")]==["sent","pending"],"Notification drift")
    check(base.query("SELECT seq FROM sqlite_sequence WHERE name=?",[EVENTS])[0]["seq"]==data["seq"],"Event sequence drift")
    check(run.interrupted_session(clients,owner) is None,"Restored session reopened")
    print("OFFLINE_RESCUE_VERIFIED tables=17 rows=656 resumed=1 external_services=simulated")

if __name__=="__main__":
    path=Path(os.environ["RUNNER_TEMP"])/"stage29-private-fixture.json"
    if sys.argv[1]=="fetch":fetch(path)
    elif sys.argv[1]=="offline":
        with tempfile.TemporaryDirectory() as d,contextlib.ExitStack() as stack:exercise(path,Path(d),stack)
