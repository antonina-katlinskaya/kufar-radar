"""Mixed native/Python writer verification on disposable fixture only."""
import json,os,sys,contextlib
from pathlib import Path
def main():
    from rehearsal.stage28.overlay_runtime import LocalDB,ROLES
    from rehearsal.stage28.cutover_rehearsal import dbopen
    from rehearsal.stage29.runtime_entry import Runtime,new_run_id
    if os.getenv("CF_ACCOUNT_ID") or os.getenv("CF_D1_API_TOKEN"):raise RuntimeError("No external access")
    root,aid,old,new,stamp=sys.argv[1:6];root=Path(root)
    cfg=json.loads((root/"config.json").read_text())
    if cfg["cut_id"]!="stage29-fixture":raise RuntimeError("Not a disposable fixture")
    clients={"baseline":LocalDB(dbopen(root/"baseline.sqlite",True))}
    clients.update({role:LocalDB(dbopen(root/(role+".sqlite"))) for role in ROLES})
    try:
        rt=Runtime(cfg,clients);rt.acquire(new_run_id("bridge"))
        ads=rt.role("ads")
        row=ads.query("SELECT * FROM kufar_ads_live WHERE ad_id=?",[aid])[0]
        assert row["price_eur"]==float(old)
        # Native physical guards and Python local guard evaluation coexist.
        ads.batch([("UPDATE kufar_ads_live SET price_eur=?,observed_at=? WHERE ad_id=?",[float(new),stamp,aid]),
                   ("INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)",[aid,stamp,"field_changed","price_eur",old,new,"mixed-python"])])
        assert ads.query("SELECT price_eur FROM kufar_ads_live WHERE ad_id=?",[aid])==[{"price_eur":float(new)}]
        # An FX-only update must remain suppressed by the original guard.
        if row["price_byn"] is not None:
            ads.execute("UPDATE kufar_ads_live SET price_byn=? WHERE ad_id=?",[row["price_byn"]+100,aid])
            assert ads.query("SELECT price_byn FROM kufar_ads_live WHERE ad_id=?",[aid])==[{"price_byn":row["price_byn"]}]
        rt.release()
        print(json.dumps({"ok":True,"python_price":float(new),"owner_released":True,"physical_guards_preserved":True}))
    finally:
        for c in clients.values():c.c.close()
if __name__=="__main__":main()
