"""Bounded five-role real D1 routing canary; no source listing records copied.

Only schema DDL from the local reference snapshot is used. All rows inserted
into the explicitly allowlisted scratch databases are synthetic.
"""
import json,os,sys,contextlib
from pathlib import Path
from rehearsal.stage28.overlay_runtime import initialize,ROLES,chunks
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage28.cutover_rehearsal import dbopen
from rehearsal.stage29.runtime_entry import Runtime,ORIGINAL,schema_metadata,SCOPED_GATE_DDL,new_run_id,remote_runtime
from rehearsal.stage29.baseline_freeze import install,freeze,user_tables
from rehearsal.stage29.d1_cutover_gate import RemoteGate
IDS={"baseline":"e6c25ad2-82f9-4438-9412-a649f0f6f2df","bir":"6cb009a7-128a-43dc-b048-3f22ddb1171a","ads":"c01a499c-2234-4887-97c9-7aaffbaf2347","bridge":"b18b4ba2-28ad-4cae-b2dd-7bca869783fa","shared":"0f850a53-d683-4c4a-b381-18b8183dc08a"}
BINDINGS={r:{"id":i,"name":"bir-overlay-stage29-routing-test-20261212-"+r} for r,i in IDS.items()}
def client(r,readonly=False):
    return D1Rest(os.environ["CF_ACCOUNT_ID"],os.environ["CF_D1_API_TOKEN"],IDS[r],readonly=readonly,expected_name=BINDINGS[r]["name"],allowed_ids=set(IDS.values()))
def prepare(source,destination):
    clients={r:client(r) for r in IDS}
    assert all(not user_tables(c) for c in clients.values()),"Scratch roles must be empty; never retry initialization"
    base=clients["baseline"]
    with contextlib.closing(dbopen(source,True)) as db:
        schema=list(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type,name"))
        assert {r[1] for r in schema if r[0]=="table"}==ORIGINAL
        for kind in ("table","index","trigger"):
            for part in chunks([(r[3],[]) for r in schema if r[0]==kind and r[2] in ORIGINAL],30):
                base.batch(part)
        auto=[r[1] for r in schema if r[0]=="table" and "AUTOINCREMENT" in r[3].upper()]
        # Synthetic high-water mark tests; no production sequence copied.
        base.batch([("INSERT INTO sqlite_sequence(name,seq) VALUES(?,100)",[t]) for t in auto])
    stamp="2026-12-12T12:00:00Z";aid="stage29-fixture-ad";bid="stage29-fixture-bir"
    base.batch([
        ("INSERT INTO bir_objects(id,house,listing_json,detail_json,first_seen,last_seen,present,missing_checks,detail_fetched_at) VALUES(?,?,?,?,?,?,1,0,?)",[bid,"Дом 4.2",'{}','{"comnat":1,"etaj":2,"obschPloschad":40,"Rassrochka10_cena":100000,"status":"Свободен"}',stamp,stamp,stamp]),
        ("INSERT INTO kufar_ads_live(ad_id,profile_id,observed_at,list_time,price_eur,price_byn,area,rooms,floor,address,title,url,raw_json,first_seen,last_seen,present) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",[aid,"fixture-profile",stamp,stamp,100000,300000,40,1,2,"fixture","fixture","https://example.invalid","{}",stamp,stamp]),
        ("INSERT INTO kufar_profiles(profile_id,account_id,company,contact_names,source,enabled,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?)",["fixture-profile","fixture-account","fixture","fixture","v7_census",1,stamp,stamp]),
        ("INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)",[aid,stamp,"appeared",None,None,None,"fixture"]),
        ("INSERT INTO service_state(key,value,updated_at) VALUES(?,?,?)",["fixture-state","initial",stamp])
    ])
    install(base,ORIGINAL);freeze(base,ORIGINAL,"stage29-remote-fixture",stamp)
    readonly=client("baseline",True)
    meta,fp=schema_metadata(readonly)
    cfg={"version":1,"cut_id":"stage29-remote-fixture","epoch":1,"schema_digest":fp,"bindings":BINDINGS}
    for role in ROLES:
        d=clients[role];initialize(d,meta,role)
        d.batch([("CREATE TABLE overlay_identity(id INTEGER PRIMARY KEY CHECK(id=1),role TEXT NOT NULL,cut_id TEXT NOT NULL,schema_digest TEXT NOT NULL)",[]),
                 ("INSERT INTO overlay_identity VALUES(1,?,?,?)",[role,cfg["cut_id"],fp])])
        for table,m in meta.items():
            if m["role"]==role:
                assert d.query("SELECT COUNT(*) AS n FROM "+table)==[{"n":0}]
    gate=RemoteGate(clients["shared"]);gate.initialize();clients["shared"].execute(SCOPED_GATE_DDL)
    gate.close(0);gate.switch(0,"overlay",roles_verified=True,backup_verified=True,quota_verified=True,all_writers_routed=True)
    Path(destination).write_text(json.dumps(cfg))
    rt=remote_runtime(destination)
    rt.acquire(new_run_id("radar"))
    assert rt.reader().query("SELECT ad_id,price_eur FROM kufar_ads_live WHERE ad_id=?",[aid])==[{"ad_id":aid,"price_eur":100000}]
    assert rt.reader().query("SELECT profile_id,contact_names FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id")==[{"profile_id":"fixture-profile","contact_names":"fixture"}]
    rt.release()
    print("STAGE29_REMOTE_PREPARED "+json.dumps({"roles":5,"original_schema_tables":17,"initial_copied_data_rows":0,"synthetic_base_rows":5,"setup_d1_metrics":{r:dict(c.metrics) for r,c in clients.items()},"production_writes":0},sort_keys=True),flush=True)
def verify(destination):
    rt=remote_runtime(destination)
    assert rt.gate.state()[1]==[]
    rt.acquire(new_run_id("radar"))
    aid="stage29-fixture-ad";bid="stage29-fixture-bir"
    assert rt.role("ads").query("SELECT price_eur FROM kufar_ads_live WHERE ad_id=?",[aid])==[{"price_eur":99000}]
    assert rt.base.query("SELECT price_eur FROM kufar_ads_live WHERE ad_id=?",[aid])==[{"price_eur":100000}]
    assert rt.role("ads").query("SELECT event_id FROM kufar_bridge_events WHERE ad_id=? ORDER BY event_id",[aid])==[{"event_id":101},{"event_id":102}]
    assert rt.role("bridge").query("SELECT version FROM proposal_applied_versions WHERE ad_id=?",[aid])==[{"version":"2026-12-12T12:01:00Z"}]
    assert rt.role("ads").query("SELECT COUNT(*) AS n FROM pending_proposals")==[{"n":0}]
    assert rt.role("bir").query("SELECT present FROM bir_objects WHERE id=?",[bid])==[{"present":0}]
    assert rt.base.query("SELECT present FROM bir_objects WHERE id=?",[bid])==[{"present":1}]
    assert rt.role("shared").query("SELECT value FROM service_state WHERE key='fixture-state'")==[{"value":"updated"}]
    assert rt.base.query("SELECT value FROM service_state WHERE key='fixture-state'")==[{"value":"initial"}]
    rt.release()
    print("STAGE29_REMOTE_ROUTING "+json.dumps({"all_roles_verified":True,"node_rpc_persisted":True,"baseline_unchanged":True,"sequence_preserved":True,"queue_acknowledged":True,"gate_released":True,"d1_metrics":rt.metrics(),"production_writes":0},sort_keys=True),flush=True)
if __name__=="__main__":
    if sys.argv[1]=="prepare":prepare(sys.argv[2],sys.argv[3])
    elif sys.argv[1]=="verify":verify(sys.argv[2])
    else:raise ValueError("Invalid canary operation")
