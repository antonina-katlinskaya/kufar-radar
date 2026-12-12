"""Focused cache safety and bounded tombstone fallback tests."""
def main():
    import sqlite3,json
    from rehearsal.stage28.overlay_runtime import LocalDB, Overlay, initialize
    a=sqlite3.connect(":memory:");b=sqlite3.connect(":memory:")
    ddl="CREATE TABLE kufar_ads_live(ad_id TEXT PRIMARY KEY,profile_id TEXT,present INTEGER,price_eur REAL)"
    a.execute(ddl)
    a.executemany("INSERT INTO kufar_ads_live VALUES(?,?,?,?)",[(str(i),"one",1,100) for i in range(600)])
    a.commit()
    meta={"kufar_ads_live":{"role":"ads","cols":["ad_id","profile_id","present","price_eur"],"pk":["ad_id"],"types":{"ad_id":"TEXT"},"ddl":ddl,"indexes":["CREATE INDEX profile_active ON kufar_ads_live(profile_id,present)"],"triggers":[],"base":True,"seq":None}}
    base=LocalDB(a);delta=LocalDB(b);initialize(delta,meta,"ads")
    x=Overlay(base,delta,meta,"ads");y=Overlay(base,delta,meta,"ads")
    profile="SELECT ad_id FROM kufar_ads_live WHERE profile_id=? AND present=1"
    point="SELECT price_eur FROM kufar_ads_live WHERE ad_id=?"
    assert len(x.query(profile,["one"]))==600
    before=base.queries
    assert x.query(point,["1"])==[{"price_eur":100.0}]
    assert base.queries==before
    assert x.query(point,["missing"])==[]
    y.execute("INSERT INTO kufar_ads_live(ad_id,profile_id,present,price_eur) VALUES(?,?,?,?)",["missing","one",1,88])
    assert x.query(point,["missing"])==[{"price_eur":88.0}]
    y.execute("UPDATE kufar_ads_live SET profile_id=? WHERE ad_id=?",["two","1"])
    assert "1" not in {r["ad_id"] for r in x.query(profile,["one"])}
    assert x.query(profile,["two"])==[{"ad_id":"1"}]
    y.execute("DELETE FROM kufar_ads_live WHERE ad_id=?",["2"])
    assert x.query(point,["2"])==[]
    y.execute("INSERT INTO kufar_ads_live(ad_id,profile_id,present,price_eur) VALUES(?,?,?,?)",["2","one",1,73])
    assert x.query(point,["2"])==[{"price_eur":73.0}]
    # Deliberately exceed the small-cache cap. A partially read tombstone list
    # must never be treated as complete. Revision change invalidates all caches.
    rev=y.rev()
    delta.batch([("UPDATE overlay_revision SET rev=?,expected=? WHERE id=1",[rev+1,rev])]+
        [("INSERT INTO overlay_deleted_kufar_ads_live VALUES(?)",[str(i)]) for i in range(3,530)])
    assert x.query(point,["529"])==[]
    rows=x.query(profile,["one"])
    assert len(rows)==73 and all(int(r["ad_id"])<3 or int(r["ad_id"])>=530 for r in rows if r["ad_id"]!="missing")
    assert a.execute("SELECT COUNT(*) FROM kufar_ads_live").fetchone()[0]==600
    print("STAGE29_CACHE "+json.dumps({"exact_row_reuse":True,"negative_cache_invalidated":True,"concurrent_revision_invalidated":True,"profile_change":True,"delete_reinsert":True,"large_tombstone_fallback":True,"baseline_unchanged":True}))
if __name__=="__main__":main()
