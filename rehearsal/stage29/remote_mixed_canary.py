"""Actual REST/Python handoff on two strictly allowlisted synthetic D1s."""
import contextlib,os,json,sqlite3
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage28.overlay_runtime import Overlay
from rehearsal.stage28.cutover_rehearsal import colinfo,ddl_for
IDS={"baseline":"0e3290a1-e939-426b-860a-c86479c4cfb0","ads":"d6ceaf09-79b7-43d5-afcc-c32fe879249c"}
def main():
    clients={r:D1Rest(os.environ["CF_ACCOUNT_ID"],os.environ["CF_D1_API_TOKEN"],i,readonly=r=="baseline",expected_name="bir-stage29-mixed-canary-20261212-"+r,allowed_ids=set(IDS.values())) for r,i in IDS.items()}
    base,d=clients["baseline"],clients["ads"]
    tables={"kufar_ads_live","kufar_bridge_events"}
    ddl=base.query("SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE tbl_name IN ('kufar_ads_live','kufar_bridge_events') AND sql IS NOT NULL AND name NOT LIKE 'canary_%' ORDER BY type,name")
    with contextlib.closing(sqlite3.connect(":memory:")) as c:
        for kind in ("table","index","trigger"):
            for row in ddl:
                if row["type"]==kind:c.execute(row["sql"])
        meta={}
        for t in tables:
            cols,pk=colinfo(c,t)
            meta[t]={"role":"ads","base":True,"cols":cols,"pk":pk,"ddl":ddl_for(c,"table",t)[0],"indexes":ddl_for(c,"index",t),"triggers":ddl_for(c,"trigger",t),"seq":100 if t=="kufar_bridge_events" else None}
    ads=Overlay(base,d,meta,"ads");aid="fixture-0"
    assert ads.query("SELECT price_eur,price_byn FROM kufar_ads_live WHERE ad_id=?",[aid])==[{"price_eur":99000.0,"price_byn":300000.0}]
    stamp="2026-12-12T00:02:00Z"
    ads.batch([("UPDATE kufar_ads_live SET price_eur=?,observed_at=? WHERE ad_id=?",[98000,stamp,aid]),("INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)",[aid,stamp,"field_changed","price_eur","99000","98000","python-middle"])])
    ads.execute("UPDATE kufar_ads_live SET price_byn=? WHERE ad_id=?",[300100,aid])
    assert ads.query("SELECT price_eur,price_byn FROM kufar_ads_live WHERE ad_id=?",[aid])==[{"price_eur":98000.0,"price_byn":300000.0}]
    assert d.query("SELECT event_id FROM kufar_bridge_events ORDER BY event_id")==[{"event_id":101},{"event_id":102}]
    # Deliberately stale CAS transaction: an independent writer advances
    # only the revision. The obsolete transaction must roll back its data.
    other=D1Rest(os.environ["CF_ACCOUNT_ID"],os.environ["CF_D1_API_TOKEN"],IDS["ads"],readonly=False,expected_name="bir-stage29-mixed-canary-20261212-ads",allowed_ids=set(IDS.values()))
    before=d.query("SELECT rev FROM overlay_revision WHERE id=1")[0]["rev"]
    other.execute("UPDATE overlay_revision SET expected=rev,rev=rev+1 WHERE id=1")
    try:d.batch([("UPDATE overlay_revision SET rev=?,expected=? WHERE id=1",[before+1,before]),("UPDATE kufar_ads_live SET price_eur=1 WHERE ad_id=?",[aid])])
    except RuntimeError:pass
    else:raise AssertionError("Stale mutation committed")
    assert d.query("SELECT price_eur FROM kufar_ads_live WHERE ad_id=?",[aid])==[{"price_eur":98000.0}]
    assert base.query("SELECT price_eur FROM kufar_ads_live WHERE ad_id=?",[aid])==[{"price_eur":100000.0}]
    print("STAGE29_REMOTE_MIXED "+json.dumps({"price":98000,"event_ids":[101,102],"fx_guard":True,"stale_cas_rolled_back":True,"baseline_unchanged":True,"metrics":{**{r:dict(c.metrics) for r,c in clients.items()},"concurrent":dict(other.metrics)},"production_writes":0},sort_keys=True),flush=True)
if __name__=="__main__":main()
