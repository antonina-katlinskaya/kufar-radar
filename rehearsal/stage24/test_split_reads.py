import json
import sqlite3
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from rehearsal.stage24.split_reads import SCHEMA, read_changed_matches, SplitSnapshotReader
from rehearsal.stage24.price_alerts import main

class DB:
    def __init__(self,path):
        self.conn=sqlite3.connect(path)
        self.conn.row_factory=sqlite3.Row
        self.reads=0
        self.writes=0
    def query(self,sql,params=None):
        rows=[dict(r) for r in self.conn.execute(sql,params or [])]
        self.reads+=len(rows)
        return rows
    def execute(self,sql,params=None):
        with self.conn:
            r=self.conn.execute(sql,params or [])
        self.writes+=max(r.rowcount,0)
    def batch(self,stmts):
        with self.conn:
            for sql,args in stmts:
                r=self.conn.execute(sql,args)
                self.writes+=max(r.rowcount,0)
    def get_state(self,key):
        return "isolated-chat"

def create(db,t):
    db.conn.execute(f"CREATE TABLE {t}({SCHEMA[t]})")

def populate(db, t, rows):
    for row in rows:
        names=list(row)
        db.execute(f"INSERT INTO {t}("+",".join(names)+") VALUES("+",".join("?" for _ in names)+")", list(row.values()))

def source_query():
    p=Path("notifications/price_alerts.py").read_text()
    return p.split('rows = db.query("""',1)[1].split('"""',1)[0].replace("julianday('now')","julianday(?)")

def setup(ads,bir,bridge,shared):
    for db,tables in [(ads,['kufar_ads_live']), (bir,['bir_objects']), (bridge,['kufar_match_proposals','kufar_reference_snapshot','kufar_price_alert_state'])]:
        for t in tables:create(db,t)
    ads.conn.executescript("CREATE TABLE kufar_bridge_events(ad_id TEXT, observed_at TEXT); CREATE INDEX kufar_bridge_events_time_ad ON kufar_bridge_events(observed_at,ad_id);")
    bir.conn.executescript("CREATE TABLE bir_events(object_id TEXT, observed_at TEXT); CREATE INDEX bir_events_time_object ON bir_events(observed_at,object_id); CREATE TABLE bir_scans(status TEXT, checked_at TEXT);")
    bridge.conn.executescript("CREATE INDEX kufar_proposals_computed_ad ON kufar_match_proposals(computed_at,ad_id); CREATE INDEX kufar_proposals_bir ON kufar_match_proposals(proposed_bir_id,ad_id); CREATE TABLE kufar_profiles(profile_id TEXT); CREATE TABLE kufar_bridge_state(profile_id TEXT); CREATE TABLE kufar_import_scans(profile_id TEXT); CREATE TABLE kufar_price_alert_queue(id INTEGER PRIMARY KEY AUTOINCREMENT,ad_id TEXT,bir_id TEXT,kufar_eur INTEGER,bir_eur INTEGER,message TEXT,created_at TEXT,status TEXT,sent_at TEXT,attempts INTEGER DEFAULT 0,error TEXT);")
    shared.conn.executescript("CREATE TABLE service_state(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT);")
    clock="2026-12-12T10:00:00+00:00";recent="2026-12-12T09:30:00+00:00";old="2026-12-10T10:00:00+00:00";since="2026-12-12T09:00:00+00:00"
    for i in range(95):
        aid=f"a{i:03}"; bid=f"b{i:03}"
        # Cover every discovery source, duplicate candidates, reference conflict,
        # missing/invalid/stale listings, nonunique proposals and all price statuses.
        populate(ads,'kufar_ads_live',[dict(ad_id=aid,profile_id='p1',present=int(i!=84),price_eur=0 if i==85 else (90 if i%3==0 else 100 if i%3==1 else 110),area=40,rooms=1,floor=2,address="test",observed_at=old if i==86 else recent,raw_json='{}',list_time=recent)])
        populate(bir,'bir_objects',[dict(id=bid,house="Дом 4.2",present=int(i!=87),detail_json=json.dumps(dict(Rassrochka10_cena=0 if i==88 else 100,status="Продан" if i==89 else "Свободен",nomerPomeschenia=i)),detail_fetched_at=old if i==90 else recent)])
        populate(bridge,'kufar_match_proposals',[dict(ad_id=aid,proposed_bir_id=bid,level="AMBIGUOUS" if i==91 else "ADDRESS_UNIQUE",computed_at=recent if i%3==0 else old)])
        if i%3==1 or i==0:ads.execute("INSERT INTO kufar_bridge_events VALUES(?,?)",[aid,recent])
        if i%3==2 or i==0:bir.execute("INSERT INTO bir_events VALUES(?,?)",[bid,recent])
        if i==92:populate(bridge,'kufar_reference_snapshot',[dict(ad_id=aid,bir_id="other")])
        if i==93:populate(bridge,'kufar_price_alert_state',[dict(ad_id=aid,bir_id=bid,kufar_eur=90,bir_eur=100,is_lower=1)])
    shared.execute("INSERT INTO service_state VALUES(?,?,?)",["price_alerts_last_checked",since,since])
    return since,clock

with tempfile.TemporaryDirectory() as tmp:
    ads,bir,bridge,shared=[DB(Path(tmp)/(n+'.sqlite')) for n in ('ads','bir','bridge','shared')]
    mono=DB(":memory:")
    since,clock=setup(ads,bir,bridge,shared)
    # Copy schema + fixture data to the independent unsplit reference database.
    for source in (ads,bir,bridge):
        for table,ddl in source.conn.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            mono.conn.execute(ddl)
            populate(mono,table,source.query("SELECT * FROM "+table))
        for ddl, in source.conn.execute("SELECT sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"):
            mono.conn.execute(ddl)
    expected=mono.query(source_query(),[since,since,since,clock,clock])
    actual=read_changed_matches(ads,bir,bridge,since,clock)
    def order(rs):return sorted(rs,key=lambda r:r['ad_id'])
    assert order(expected)==order(actual),(len(expected),len(actual))
    assert {x['review_status'] for x in actual}=={'PRICE_REVIEW','PRICE_HIGHER','NO_PRICE_GAP'}
    reader=SplitSnapshotReader(bir,ads,bridge)
    assert reader.query("SELECT id FROM bir_objects WHERE id=?",['b000'])==[{'id':'b000'}]
    assert reader.query("SELECT ad_id FROM kufar_ads_live WHERE ad_id=?",['a000'])==[{'ad_id':'a000'}]
    assert reader.query("SELECT profile_id FROM kufar_profiles")==[]
    try:reader.query("SELECT * FROM kufar_ads_live JOIN bir_objects")
    except ValueError:pass
    else:raise AssertionError("cross-database JOIN allowed")
    delivered=[]
    class MockTelegram:
        def send(self,chat,message,**kwargs):
            assert chat=="isolated-chat"
            delivered.append(message)
            return {"ok":True}
    kwargs=dict(owner_db=shared,ads_db=ads,bir_db=bir,bridge_db=bridge,shared_db=shared,telegram_factory=MockTelegram,clock=datetime.fromisoformat(clock))
    result=main(**kwargs)
    expected_new=sum(x['review_status']=='PRICE_REVIEW' and not(x['previous_bir_id']==x['bir_id'] and x['previous_lower']==1 and x['previous_kufar']==90 and x['previous_bir']==100) for x in expected)
    assert result['queued']==expected_new
    assert result['sent']==min(10,expected_new)
    assert len(delivered)==result['sent']
    # Replay old cursor deliberately: existing state must suppress duplicate alert rows.
    shared.execute("UPDATE service_state SET value=? WHERE key='price_alerts_last_checked'",[since])
    result2=main(**kwargs)
    assert result2['queued']==0
    assert bridge.query("SELECT COUNT(*) AS n FROM kufar_price_alert_queue")[0]['n']==expected_new
    for db in (ads,bir,bridge,shared,mono):
        assert db.query("PRAGMA integrity_check")[0]['integrity_check']=='ok'
        db.conn.close()
    print(json.dumps(dict(stage24_split_alerts=True,reference_rows=len(expected),split_rows=len(actual),new_alerts=expected_new,duplicate_alerts=0,snapshot_routes=True,production_writes=0,telegram_real_messages=0)))
