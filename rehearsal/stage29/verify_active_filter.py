"""Exact Python active Bir predicate test, no live database."""
def main():
    import sqlite3,json
    from rehearsal.stage28.overlay_runtime import LocalDB,Overlay,initialize
    a,b=sqlite3.connect(":memory:"),sqlite3.connect(":memory:")
    ddl="CREATE TABLE bir_objects(id TEXT PRIMARY KEY,present INTEGER NOT NULL CHECK(present IN (0,1)),house TEXT NOT NULL)"
    a.execute(ddl);a.executemany("INSERT INTO bir_objects VALUES(?,?,?)",[("id"+str(i),1,"original") for i in range(600)]);a.commit()
    meta={"bir_objects":{"role":"bir","cols":["id","present","house"],"pk":["id"],"types":{"id":"TEXT"},"ddl":ddl,"indexes":["CREATE INDEX active_idx ON bir_objects(present)"],"triggers":[],"base":True,"seq":None}}
    d=LocalDB(b);initialize(d,meta,"bir")
    d.batch([("INSERT INTO bir_objects VALUES(?,?,?)",["id0",0,"retired"]),("INSERT INTO bir_objects VALUES(?,?,?)",["id1",1,"changed"]),("INSERT INTO bir_objects VALUES(?,?,?)",["new",1,"new"]),("INSERT INTO overlay_deleted_bir_objects VALUES(?)",["id2"])])
    x=Overlay(LocalDB(a),d,meta,"bir");q="SELECT id,house FROM bir_objects WHERE present=1"
    before=d.queries;rows=x.query(q);calls=d.queries-before
    assert calls<=5 and len(rows)==599
    by={r["id"]:r["house"] for r in rows}
    assert "id0" not in by and "id2" not in by and by["id1"]=="changed" and by["new"]=="new"
    d.batch([("UPDATE overlay_revision SET rev=1,expected=0 WHERE id=1",[])]+[("INSERT INTO overlay_deleted_bir_objects VALUES(?)",["id"+str(i)]) for i in range(3,530)])
    rows=x.query(q);assert len(rows)==72
    assert all(r["id"] in ("id1","new") or int(r["id"][2:])>=530 for r in rows)
    assert a.execute("SELECT COUNT(*) FROM bir_objects").fetchone()[0]==600
    a.close();b.close()
    print("STAGE29_PYTHON_ACTIVE_FILTER "+json.dumps({"initial_delta_queries":calls,"large_tombstone_fallback":True,"inactive_override_suppressed":True,"baseline_unchanged":True}))
if __name__=="__main__":main()
