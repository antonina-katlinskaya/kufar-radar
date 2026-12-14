"""Independent journal replay: local fixtures only; no cloud credentials."""
import sqlite3
import pytest
from rehearsal.stage28.overlay_runtime import LocalDB
from .runtime_entry import ORIGINAL, digest
from . import independent_delta_recovery as recovery

def fixture(path):
    with sqlite3.connect(path) as c:
        for table in sorted(ORIGINAL):
            key = "INTEGER PRIMARY KEY AUTOINCREMENT" if table == "bir_events" else "TEXT PRIMARY KEY"
            c.execute(f'CREATE TABLE "{table}" (id {key}, body TEXT)')
        c.execute("INSERT INTO bir_events VALUES (1,'history')")
        c.execute("INSERT INTO bir_objects VALUES ('old','before'),('gone','retired')")
        c.execute("INSERT INTO kufar_price_alert_queue VALUES ('q','pending')")
        c.execute("CREATE TRIGGER keep_history BEFORE DELETE ON bir_events BEGIN SELECT RAISE(ABORT,'historical'); END")
        c.commit()
        return recovery.fingerprint(c)

def plan():
    cfg = {"cut_id": "local-independent-test"}
    data = {t:dict(rows=[],deleted=[],seq=None) for t in ORIGINAL}
    data["bir_events"].update(rows=[dict(id=2,body="event")],seq=2)
    data["bir_objects"].update(rows=[dict(id="old",body="after")],deleted=[dict(id="gone")])
    data["kufar_price_alert_queue"]["rows"]=[dict(id="q",body="sent")]
    return cfg,data,digest(dict(config=cfg,delta=data))

def test_journal_and_restore(tmp_path):
    source=tmp_path/"source.sqlite"
    output=tmp_path/"recovered.sqlite"
    fp=fixture(source)
    cfg,data,pin=plan()
    with sqlite3.connect(":memory:") as c:
        db=LocalDB(c)
        recovery.store(db,cfg,data,pin,lambda:None)
        recovered=recovery.read(db,cfg,pin)
        assert recovered==data
        writes=db.writes
        recovery.store(db,cfg,data,pin,lambda:None)
        assert db.writes==writes
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM stage29_return_parts")
        with pytest.raises(RuntimeError):
            recovery.read(db,cfg,"0"*64)
    result=recovery.restore_local(source,output,cfg,recovered,pin,fp)
    assert result["source_unchanged"] and not result["activated"]
    with sqlite3.connect(output) as c:
        assert c.execute("SELECT * FROM bir_events ORDER BY id").fetchall()==[(1,"history"),(2,"event")]
        assert c.execute("SELECT * FROM bir_objects").fetchall()==[("old","after")]
        assert c.execute("SELECT body FROM kufar_price_alert_queue").fetchone()==("sent",)
        assert c.execute("SELECT seq FROM sqlite_sequence WHERE name='bir_events'").fetchone()==(2,)
        assert recovery.fingerprint(c)==result["fingerprint"]
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("DELETE FROM bir_events")
    with sqlite3.connect(source) as c:
        assert recovery.fingerprint(c)==fp
    with pytest.raises(RuntimeError,match="overwrite"):
        recovery.restore_local(source,output,cfg,recovered,pin,fp)

def test_reject_stale_anchor_and_historical_collision(tmp_path):
    source=tmp_path/"source.sqlite"
    output=tmp_path/"recovered.sqlite"
    fp=fixture(source)
    cfg,data,pin=plan()
    with pytest.raises(RuntimeError,match="Wrong anchor"):
        recovery.restore_local(source,output,cfg,data,pin,"0"*64)
    data["bir_events"]["rows"]=[dict(id=1,body="changed")]
    pin=digest(dict(config=cfg,delta=data))
    with pytest.raises(RuntimeError,match="Historical key collision"):
        recovery.restore_local(source,output,cfg,data,pin,fp)
    assert not output.exists()
