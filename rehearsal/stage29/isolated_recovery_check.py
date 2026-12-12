"""One isolated D1 target, four in-memory roles, no production data writes."""
import os, uuid, collections
from unittest.mock import patch
import pysqlite3 as sqlite
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage28.overlay_runtime import LocalDB, ROLES
from . import prepare_inactive_roles as prep, baseline_freeze as seal
from .runtime_entry import SCHEMA_SQL, ORIGINAL, schema_metadata
from .finalize_inactive_roles import finalize
from .daily_checkpoint import account_usage
from .trial_capacity import check
from .sealed_recovery import recover
from .d1_cutover_gate import RemoteGate

target = "b8b966cd-4278-4236-9125-f70022eca69d"
name = "bir-stage29-recovery-check-20261213"
account, token, analytics = [os.environ[k] for k in ("CF_ACCOUNT_ID","CF_D1_API_TOKEN","CF_D1_ANALYTICS_TOKEN")]
prod = prep.BINDINGS["baseline"]
source = D1Rest(account,token,prod["id"],readonly=True,expected_name=prod["name"],allowed_ids={prod["id"]})
usage = account_usage(account,analytics)
size = source._req("",None)["file_size"]
print("CAPACITY",size,usage,flush=True)
check(size,usage)
base = D1Rest(account,token,target,readonly=False,expected_name=name,allowed_ids={target})
seq_sql = "SELECT name,seq FROM sqlite_sequence ORDER BY name"
if not base.query(SCHEMA_SQL):
    schema = source.query(SCHEMA_SQL)
    seq = source.query(seq_sql)
    ddl = [(r["sql"],[]) for kind in ("table","index","trigger") for r in schema
           if r["type"]==kind and r["tbl_name"] in ORIGINAL and not r["name"].startswith("stage29_")]
    assert len([r for r in schema if r["type"]=="table"])==len(ORIGINAL)
    base.batch(ddl+[("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",[r["name"],r["seq"]]) for r in seq])
    seal.install(base,ORIGINAL)
    seal.freeze(base,ORIGINAL,"isolated-recovery","2026-12-13T00:00:00Z")
assert seal.verify(base,ORIGINAL)[0]["cut_id"]=="isolated-recovery"
initial=base.query(seq_sql)
meta,_=schema_metadata(base)
clients={"baseline":base}
bindings={"baseline":dict(id=target,name=name)}
for role in ROLES:
    db=LocalDB(sqlite.connect(":memory:"))
    db.metrics=collections.Counter()
    db.uncertain_write=False
    clients[role]=db
    bindings[role]=dict(id=str(uuid.uuid4()),name="bir-overlay-fixture-"+role)
prep.prepare(clients)
cfg=finalize(clients,bindings,"isolated-recovery",apply=True)["config"]
gate=RemoteGate(clients["shared"])
gate.switch(0,"overlay",roles_verified=True,backup_verified=True,quota_verified=True,all_writers_routed=True)
gate.close(1)
t="kufar_bridge_events"
d=clients[meta[t]["role"]]
eid=meta[t]["seq"]+1
d.execute("INSERT INTO kufar_bridge_events(event_id,ad_id,observed_at,event_type,scan_id) VALUES(?,?,?,?,?)",
          [eid,"fixture","2026-12-13T00:00:00Z","fixture","fixture"])
def factory(a,b,db_id,**kw):
    if db_id==target:return D1Rest(a,b,target,**kw)
    return next(clients[k] for k in ROLES if bindings[k]["id"]==db_id and kw["readonly"])
def isolated(c):
    return c["bindings"]==bindings and gate.state()==({"mode":"overlay","epoch":1,"closed":1},[])
with patch.object(prep,"BINDINGS",bindings),patch("rehearsal.stage28.d1_overlay_transport.D1Rest",factory):
    def run(p=None):return recover(account,token,analytics,cfg,initial,isolated,expected_plan=p)
    preview=run()
    assert preview["rows"]==1
    p=preview["plan_digest"]
    result=run(p)
    assert result["applied"] and result["mutations"]>0
    assert run(p)["mutations"]==0
    assert base.query("SELECT event_id,ad_id FROM kufar_bridge_events")==[{"event_id":eid,"ad_id":"fixture"}]
    assert seal.verify(base,ORIGINAL)
    print("SEALED_D1_OK",result,"retry_mutations=0 production_writes=0")
