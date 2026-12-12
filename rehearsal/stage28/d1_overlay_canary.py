"""Bounded real Cloudflare test: only 12 synthetic base rows and a handful of changes.
Never connects to existing production databases. Never logs row contents or keys.
"""
import os,json,sqlite3
from .d1_overlay_transport import D1Rest
from .overlay_runtime import Overlay,initialize
BASE="081fb322-438e-4524-beb4-7138adfdf509"
DELTA="3837f2cb-d3b5-4963-a005-d2f152cceeda"
IDS={BASE,DELTA}
A=os.environ["CF_ACCOUNT_ID"];T=os.environ["CF_D1_API_TOKEN"]
NAMES={BASE:"bir-overlay-stage28-base-test-20261212",DELTA:"bir-overlay-stage28-delta-test-20261212"}
def bind(id,readonly):
    return D1Rest(A,T,id,readonly=readonly,expected_name=NAMES[id],allowed_ids=IDS)
DDL=[
"CREATE TABLE kufar_ads_live(ad_id TEXT PRIMARY KEY,profile_id TEXT NOT NULL,price_eur REAL,present INTEGER NOT NULL,raw_json TEXT NOT NULL)",
"CREATE INDEX test_profile ON kufar_ads_live(profile_id,present)",
"CREATE TABLE kufar_bridge_events(event_id INTEGER PRIMARY KEY AUTOINCREMENT,ad_id TEXT NOT NULL,observed_at TEXT NOT NULL,event_type TEXT NOT NULL,field TEXT,old_value TEXT,new_value TEXT,scan_id TEXT)",
"CREATE INDEX test_events ON kufar_bridge_events(observed_at)",
"CREATE TABLE pending_proposals(ad_id TEXT PRIMARY KEY,version TEXT NOT NULL,payload TEXT NOT NULL)"]
def meta():
    with sqlite3.connect(":memory:") as d:
        for x in DDL:d.execute(x)
        out={}
        for t in ("kufar_ads_live","kufar_bridge_events","pending_proposals"):
            rows=list(d.execute("PRAGMA table_info("+t+")"))
            out[t]={"role":"ads","cols":[x[1] for x in rows],"pk":[x[1] for x in sorted(rows,key=lambda x:x[5]) if x[5]],"types":{x[1]:x[2] for x in rows},"ddl":d.execute("SELECT sql FROM sqlite_schema WHERE name=?",(t,)).fetchone()[0],"indexes":[x[0] for x in d.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",(t,))],"triggers":[],"base":t!="pending_proposals","seq":50 if t=="kufar_bridge_events" else None}
        return out
def main():
    init=bind(BASE,False);delta=bind(DELTA,False)
    assert not init.query("SELECT name FROM sqlite_schema WHERE type='table' AND name<>'_cf_KV'")
    assert not delta.query("SELECT name FROM sqlite_schema WHERE type='table' AND name<>'_cf_KV'")
    init.batch([(x,[]) for x in DDL[:4]])
    stmts=[("INSERT INTO kufar_ads_live VALUES(?,?,?,?,?)",[f"fixture-{i}","test-profile",100+i,1,"{}"]) for i in range(12)]
    stmts.append(("INSERT INTO kufar_bridge_events(event_id,ad_id,observed_at,event_type) VALUES(?,?,?,?)",[50,"fixture-0","2026-12-12T00:00:00Z","appeared"]))
    init.batch(stmts)
    base=bind(BASE,True);initialize(delta,meta(),"ads")
    db=Overlay(base,delta,meta(),"ads")
    assert len(db.query("SELECT ad_id FROM kufar_ads_live WHERE profile_id=? AND present=1",["test-profile"]))==12
    assert delta.query("SELECT COUNT(*) AS n FROM kufar_ads_live")[0]["n"]==0
    # Change one historical row, atomically preserve the event and pending job.
    db.batch([("UPDATE kufar_ads_live SET price_eur=? WHERE ad_id=?",[75,"fixture-0"]),
              ("INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)",["fixture-0","2026-12-12T01:00:00Z","field_changed","price_eur","100","75","test"]),
              ("INSERT INTO pending_proposals(ad_id,version,payload) VALUES(?,?,?)",["fixture-0","1","{}"])])
    assert db.query("SELECT price_eur FROM kufar_ads_live WHERE ad_id=?",["fixture-0"])==[{"price_eur":75}]
    assert base.query("SELECT price_eur FROM kufar_ads_live WHERE ad_id=?",["fixture-0"])==[{"price_eur":100}]
    assert delta.query("SELECT COUNT(*) AS n FROM kufar_ads_live")[0]["n"]==1
    assert db.query("SELECT event_id FROM kufar_bridge_events ORDER BY event_id")==[{"event_id":50},{"event_id":51}]
    db.execute("UPDATE kufar_ads_live SET present=0 WHERE ad_id=?",["fixture-1"])
    db.execute("UPDATE kufar_ads_live SET profile_id=? WHERE ad_id=?",["test-other","fixture-2"])
    db.execute("DELETE FROM kufar_ads_live WHERE ad_id=?",["fixture-3"])
    ids={x["ad_id"] for x in db.query("SELECT ad_id FROM kufar_ads_live WHERE profile_id=? AND present=1",["test-profile"])}
    assert len(ids)==9 and not ids&{"fixture-1","fixture-2","fixture-3"}
    assert db.query("SELECT ad_id FROM kufar_ads_live WHERE profile_id=? AND present=1",["test-other"])==[{"ad_id":"fixture-2"}]
    assert not db.query("SELECT ad_id FROM kufar_ads_live WHERE ad_id=?",["fixture-3"])
    assert base.query("SELECT COUNT(*) AS n FROM kufar_ads_live")[0]["n"]==12
    rev=db.rev()
    rejected=False
    try:
        delta.batch([("UPDATE overlay_revision SET rev=?,expected=? WHERE id=1",[rev+1,rev-1]),
                     ("DELETE FROM kufar_ads_live WHERE ad_id=?",["fixture-0"])])
    except RuntimeError:rejected=True
    assert rejected and db.rev()==rev and db.query("SELECT price_eur FROM kufar_ads_live WHERE ad_id=?",["fixture-0"])==[{"price_eur":75}]
    # Reopen actual remote transport and verify independent persisted state.
    reopened=Overlay(bind(BASE,True),bind(DELTA,False),meta(),"ads")
    assert reopened.query("SELECT COUNT(*) AS n FROM pending_proposals")[0]["n"]==1
    assert len(reopened.query("SELECT ad_id FROM kufar_ads_live WHERE profile_id=? AND present=1",["test-profile"]))==9
    assert reopened.query("SELECT event_id FROM kufar_bridge_events ORDER BY event_id")[-1]["event_id"]==51
    try:base.execute("DELETE FROM kufar_ads_live WHERE ad_id=?",["fixture-0"])
    except ValueError:pass
    else:raise AssertionError("Baseline write accepted")
    print("OVERLAY_D1_CANARY "+json.dumps({"initial_duplicate_data_rows":0,"base_rows":12,"changed_rows":delta.query("SELECT COUNT(*) AS n FROM kufar_ads_live")[0]["n"],"tombstones":delta.query("SELECT COUNT(*) AS n FROM overlay_deleted_kufar_ads_live")[0]["n"],"history_sequence_preserved":True,"atomic_revision_guard":True,"reopened_state_verified":True,"readonly_baseline_verified":True,"base_seed_metrics":dict(init.metrics),"baseline_read_metrics":dict(base.metrics+reopened.base.metrics),"delta_metrics":dict(delta.metrics+reopened.delta.metrics),"production_writes":0},sort_keys=True),flush=True)
if __name__=="__main__":main()
