import sqlite3
import pytest
from rehearsal.stage29 import grouped_return as gr
from rehearsal.stage29.replay_values import materialize
from rehearsal.stage28.overlay_runtime import LocalDB

def test_compact_bir_keeps_old_cut_and_limits():
    usage=dict(date="2026-12-14",read=3500000,write=68000)
    old={"cut_id":f"trial-{gr.PHYSICAL}-payload-groups-123-1"}
    new={"cut_id":gr.new_cut("123-1")}
    assert gr.active(old) and gr.active(new)
    assert not gr.compact_bir(old) and gr.compact_bir(new)
    assert gr.physical_limit(old)==554352 and gr.physical_limit(new)==528352
    size=487_600_000
    a=gr.check(size,usage,day=usage["date"],cfg=old)
    b=gr.check(size,usage,day=usage["date"],cfg=new)
    assert b["trial_rows_limit"]==a["trial_rows_limit"]==656
    assert b["estimated_remaining_bytes"]-a["estimated_remaining_bytes"]==78000
    assert not b["authorization_to_activate"]

def test_bir_meter_checks_lossless_bound_and_preserves_original_limit():
    cfg={"cut_id":gr.new_cut("123-1")}
    # Non-Bir roles have no payload in this local fixture, but need their
    # pinned tables to build the complete trigger inventory.
    meta={t:dict(role=r,cols=["id","body"],pk=["id"],base=True)
          for r,t in (("bir","bir_objects"),("ads","kufar_ads_live"),("bridge","kufar_match_proposals"),("shared","service_state"))}
    # Ads trigger generator needs the true raw field name.
    meta["kufar_ads_live"]["cols"]=["id","raw_json"]
    stmts=gr.plans(meta,cfg)["bir"]
    with sqlite3.connect(":memory:") as c:
        c.execute("CREATE TABLE bir_objects(id TEXT PRIMARY KEY,body TEXT)")
        c.execute("CREATE TABLE overlay_deleted_bir_objects(id TEXT PRIMARY KEY)")
        d=LocalDB(c)
        d.batch(stmts)
        rows=[{"id":str(i),"body":"x"*4800} for i in range(30)]
        d.batch([("INSERT INTO bir_objects VALUES(?,?)",[r["id"],r["body"]]) for r in rows])
        exact=materialize(meta["bir_objects"],dict(rows=rows,deleted=[],seq=None))[1]
        assert d.query("SELECT n,bound_bytes FROM stage29_window")==[dict(n=30,bound_bytes=exact)]
        with pytest.raises(sqlite3.IntegrityError):
            d.execute("UPDATE bir_objects SET body=? WHERE id='0'",["x"*30000])
        assert d.query("SELECT n,bound_bytes FROM stage29_window")==[dict(n=30,bound_bytes=exact)]
        with pytest.raises(sqlite3.IntegrityError):
            d.execute("INSERT INTO bir_objects VALUES('31','x')")
        d.execute("DELETE FROM bir_objects WHERE id='0'")
        assert d.query("SELECT n FROM stage29_window")==[dict(n=29)]
