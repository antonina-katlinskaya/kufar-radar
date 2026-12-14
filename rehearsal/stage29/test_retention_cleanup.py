import json,sqlite3
from rehearsal.stage29.retention_cleanup import cleanup,compress,compact_inactive,original,projection
from rehearsal.stage27.envelope import sha

def test_raw_projection_and_recovery():
    o={"category":1010,"account_id":"demo","account_parameters":[{"p":"contact_person","v":"Synthetic"}],
       "ad_parameters":[{"p":"year_built","v":2027},{"p":"size","v":40}],"extra":"x"*6000}
    raw=json.dumps(o)
    packed=compress(raw)
    assert len(packed)<len(raw)
    assert original(packed)==(raw.encode(),o)
    assert all(json.loads(packed)[k]==v for k,v in projection(o).items())
    short=json.loads(compact_inactive(packed))
    assert short["_radar_inactive_compact_v"]==1
    assert short["_radar_original_sha256"]==sha(raw.encode())
    assert all(short[k]==v for k,v in projection(o).items())
    assert "extra" not in short
    assert compact_inactive(json.dumps(short))==json.dumps(short)
    ref='{"_radar_raw_ref":{"v":1}}'
    assert compact_inactive(ref)==ref and compress(ref)==ref

def test_policy_preserves_active_recent_and_latest():
    db=sqlite3.connect(":memory:")
    db.executescript("""
    CREATE TABLE kufar_profiles(profile_id TEXT PRIMARY KEY,source TEXT);
    CREATE TABLE kufar_ads_live(ad_id TEXT PRIMARY KEY,profile_id TEXT,present INTEGER,raw_json TEXT);
    CREATE TABLE kufar_bridge_seen_state(profile_id TEXT);
    CREATE TABLE kufar_bridge_state(profile_id TEXT);
    CREATE TABLE kufar_employee_profile_map(profile_id TEXT);
    CREATE TABLE kufar_profile_cycle_seen(profile_id TEXT);
    CREATE TABLE kufar_reference_snapshot(profile_id TEXT);
    CREATE TABLE kufar_import_scans(scan_id TEXT PRIMARY KEY,profile_id TEXT,observed_at TEXT,status TEXT);
    CREATE TABLE bir_scans(scan_id TEXT PRIMARY KEY,house TEXT,checked_at TEXT,status TEXT);
    CREATE TABLE service_state(key TEXT,value TEXT);
    CREATE TABLE kufar_bridge_events(ad_id TEXT,event_type TEXT,field TEXT,observed_at TEXT);
    CREATE TABLE bir_events(event_type TEXT,field TEXT,observed_at TEXT);
    CREATE TABLE kufar_match_proposals(ad_id TEXT,computed_at TEXT);
    INSERT INTO kufar_profiles VALUES ('known','v7_census'),('orphan','market_discovery'),('linked','market_discovery'),('map','market_discovery');
    INSERT INTO kufar_employee_profile_map VALUES ('map');
    INSERT INTO service_state VALUES ('price_alerts_last_checked','2026-12-13T00:00:00Z');
    INSERT INTO kufar_bridge_events VALUES ('old','disappeared',NULL,'2026-12-01T00:00:00Z'),
      ('recent','disappeared',NULL,'2026-12-12T00:00:00Z'),
      ('old','field_changed','price_byn','2026-12-01T00:00:00Z'),
      ('old','field_changed','price_eur','2026-12-01T00:00:00Z'),
      ('live','field_changed','price_byn','2026-12-14T00:00:00Z');
    INSERT INTO bir_events VALUES ('detail_changed','cenaBYN','2026-12-01T00:00:00Z'),
      ('detail_changed','cena','2026-12-01T00:00:00Z');
    INSERT INTO kufar_match_proposals VALUES ('old','2026-12-01T00:00:00Z'),('recent','2026-12-01T00:00:00Z'),('live','2026-12-01T00:00:00Z');
    INSERT INTO kufar_import_scans VALUES ('a','known','2026-10-01','ok'),('b','known','2026-10-02','ok'),
      ('c','known','2026-10-03','rejected'),('d','known','2026-12-14','rejected');
    INSERT INTO bir_scans VALUES ('a','house','2026-10-01','ok'),('b','house','2026-10-02','ok');
    """)
    raw=json.dumps({"category":1010,"account_id":"linked","extra":"x"*6000})
    db.executemany("INSERT INTO kufar_ads_live VALUES (?,?,?,?)",[("old","known",0,raw),("recent","known",0,raw),("missing","known",0,raw),("live","linked",1,raw)])
    result=cleanup(db,"2026-12-14T21:29:19Z",market_compress=True)
    assert result["profiles_deleted"]==1 and result["inactive_cards"]==1 and result["market_cards"]==1
    assert result["proposals_deleted"]==1 and result["kufar_byn_events_deleted"]==1 and result["bir_byn_events_deleted"]==1
    assert {r[0] for r in db.execute("SELECT profile_id FROM kufar_profiles")}=={"known","linked","map"}
    records=dict(db.execute("SELECT ad_id,raw_json FROM kufar_ads_live"))
    assert len(records)==4 and records["recent"]==records["missing"]==raw
    assert original(records["live"])[0]==raw.encode()
    assert json.loads(records["old"])["_radar_inactive_compact_v"]==1
    assert {r[0] for r in db.execute("SELECT scan_id FROM kufar_import_scans")}=={"b","d"}
    assert db.execute("SELECT scan_id FROM bir_scans").fetchall()==[("b",)]
    assert db.execute("SELECT count(*) FROM kufar_bridge_events WHERE field='price_eur'").fetchone()[0]==1
    assert db.execute("SELECT count(*) FROM kufar_bridge_events WHERE field='price_byn'").fetchone()[0]==1
