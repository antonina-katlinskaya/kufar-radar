"""System comparison on a real restored backup. Reports aggregate counts only."""
import asyncio, contextlib, hashlib, io, json, os, socket, sys, tempfile
from pathlib import Path
from datetime import datetime, timezone, timedelta
from dataclasses import asdict
from collections import Counter
import pysqlite3 as sqlite
from rehearsal.stage25.analytics import quote,copy_table,build_analytics_stage
from rehearsal.stage24.schema_additions import ADDITIONS
from rehearsal.stage24.split_reads import read_changed_matches
from rehearsal.stage24 import source_snapshot as candidate, price_alerts as alerts
from radar import source_snapshot as reference, main as radar_main, raw_payload
from radar.audit import AuditSession
from radar.matcher import inventory_first_match
from radar.models import KufarListing,BirListing
from radar import store

assert not os.getenv("CF_D1_API_TOKEN"),"Credentials must not be available in the test"
def denied(*a,**k):raise RuntimeError("Network forbidden during isolated test")
socket.socket.connect=denied
socket.socket.connect_ex=denied
raw_payload.read_archived_payload=denied

class DB:
    def __init__(self,conn):self.conn=conn
    def query(self,sql,params=None):return [dict(x) for x in self.conn.execute(sql,params or [])]
    def execute(self,sql,params=None):
        with self.conn:self.conn.execute(sql,params or [])
    def batch(self,stmts):
        with self.conn:
            for sql,args in stmts:self.conn.execute(sql,args)
    def get_state(self,key,default=None):
        r=self.query("SELECT value FROM state WHERE key=?",[key])
        return r[0]["value"] if r else default
    def set_state(self,key,value):
        self.execute("INSERT INTO state(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",[key,str(value),clock.isoformat()])

def dbopen(path):
    c=sqlite.connect(str(path));c.row_factory=sqlite.Row;return c
def digest(c,t):
    # stable across physical row order and indexes; preserve duplicates
    h=hashlib.sha256();n=0
    cols=[r[1] for r in c.execute("PRAGMA table_info("+quote(t)+")")]
    pk=[r[1] for r in sorted(c.execute("PRAGMA table_info("+quote(t)+")"),key=lambda r:r[5]) if r[5]]
    order=pk or cols
    for row in c.execute("SELECT * FROM "+quote(t)+" ORDER BY "+",".join(quote(x) for x in order)):
        b=repr(tuple(row)).encode();h.update(len(b).to_bytes(8,"big"));h.update(b);n+=1
    return n,h.hexdigest()
def compare_rows(a,b):
    return Counter(json.dumps(x,ensure_ascii=False,sort_keys=True,default=str) for x in a)==Counter(json.dumps(x,ensure_ascii=False,sort_keys=True,default=str) for x in b)
def count(c,t):return c.execute("SELECT COUNT(*) FROM "+quote(t)).fetchone()[0]
def outcome(fn):
    try:return True,fn()
    except Exception as e:return False,(type(e).__name__,str(e))
def parse(s):
    v=datetime.fromisoformat(s.replace("Z","+00:00"))
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)

src=dbopen(sys.argv[1])
clock=max(parse(src.execute("SELECT MAX(checked_at) FROM bir_scans WHERE status='ok'").fetchone()[0]),parse(src.execute("SELECT MAX(last_success_at) FROM kufar_bridge_state").fetchone()[0]))
class Frozen(datetime):
    @classmethod
    def now(cls,tz=None):return clock.astimezone(tz) if tz else clock.replace(tzinfo=None)
for m in (reference,candidate,radar_main,store):m.datetime=Frozen
report={"snapshot_clock":clock.isoformat(),"production_writes":0,"network_requests":0}
with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp)
    names=[r[0] for r in src.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    groups={"bir":[n for n in names if n.startswith("bir_")],"ads":["kufar_ads_live","kufar_bridge_events"],"bridge":[n for n in names if n.startswith("kufar_") and n not in ("kufar_ads_live","kufar_bridge_events")],"shared":[n for n in names if not n.startswith(("bir_","kufar_"))]}
    assert sorted(sum(groups.values(),[]))==names
    conns={g:dbopen(root/(g+".sqlite")) for g in groups}
    checks={}
    for role,ts in groups.items():
        dest=conns[role]
        for t in ts:
            copy_table(src,dest,t)
            original=digest(src,t);copied=digest(dest,t)
            assert original==copied,t
            checks[t]=original[0]
            for sql, in src.execute("SELECT sql FROM sqlite_schema WHERE type='trigger' AND tbl_name=?",(t,)):
                dest.execute(sql)
        if src.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
            for n,seq in src.execute("SELECT name,seq FROM sqlite_sequence"):
                if n in ts:
                    dest.execute("DELETE FROM sqlite_sequence WHERE name=?",(n,))
                    dest.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",(n,seq))
                    assert dest.execute("SELECT seq FROM sqlite_sequence WHERE name=?",(n,)).fetchone()[0]==seq
        for ddl in ADDITIONS.get(role,()):dest.execute(ddl)
        dest.commit()
        assert dest.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    report["restored_tables"]=checks
    report["restored_total_rows"]=sum(checks.values())
    report["physical_database_roles"]=list(groups)
    print("STAGE25_RESTORED",json.dumps({"tables":len(checks),"rows":sum(checks.values())}),flush=True)
    views={n:s for n,s in src.execute("SELECT name,sql FROM sqlite_schema WHERE type='view'")}
    # Evaluate both old and new views at exactly the same instant.
    for n,s in views.items():
        src.execute("DROP VIEW "+quote(n))
    fixed={n:s.replace("julianday('now')","julianday('"+clock.isoformat()+"')") for n,s in views.items()}
    for n in sorted(fixed,key=lambda x:x!="bir_current_residential"):src.execute(fixed[n])
    src.commit()
    stage=dbopen(root/"analytics.sqlite")
    build_analytics_stage(conns,stage,fixed)
    report["analytics_views"]={}
    for n in fixed:
        a,b=digest(src,n),digest(stage,n)
        assert a==b,n
        report["analytics_views"][n]=a[0]
    stage.close()
    print("STAGE25_ANALYTICS",json.dumps(report["analytics_views"]),flush=True)
    dbs={n:DB(c) for n,c in conns.items()}
    old=DB(src)
    new=candidate.history_db(bir_db=dbs["bir"],ads_db=dbs["ads"],bridge_db=dbs["bridge"])
    orig=outcome(lambda:reference.load_bir_snapshot(old))
    cand=outcome(lambda:candidate.load_bir_snapshot(new))
    assert orig==cand,"Bir snapshot differs"
    report["bir_snapshot"]={"ok":orig[0],"objects":len(orig[1][0]) if orig[0] else 0}
    assert orig[0],"Bir snapshot rejected by both implementations"
    profiles=old.query("SELECT profile_id,contact_names FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id")
    assert compare_rows(profiles,new.query("SELECT profile_id,contact_names FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id"))
    report["profiles"]={"census":len(profiles),"accepted":0,"rejected_by_same_guard":0,"active_ads":0}
    archived=conns["ads"].execute("SELECT COUNT(*) FROM kufar_ads_live WHERE present=1 AND json_type(raw_json,'$._radar_raw_ref') IS NOT NULL").fetchone()[0]
    report["active_archived_payloads"]=archived
    sample=[]
    accepted=[]
    for p in profiles:
        pid=p["profile_id"]
        a=outcome(lambda:reference.load_kufar_profile_snapshot(old,pid))
        b=outcome(lambda:candidate.load_kufar_profile_snapshot(new,pid))
        assert a==b,"Profile snapshot differs"
        if a[0]:
            items=a[1][0];report["profiles"]["accepted"]+=1;report["profiles"]["active_ads"]+=len(items)
            accepted.append(p)
            residential=[x for x in items if not radar_main.is_commercial_listing(x)]
            sample.extend(sorted(residential,key=lambda x:x.ad_id)[:4])
        else:
            report["profiles"]["rejected_by_same_guard"]+=1
            if "Network forbidden" in a[1][1] or "compressed" in a[1][1]:raise RuntimeError("Archived or corrupt active payload prevents isolated snapshot verification")
    assert accepted,"No fresh profiles in backup"
    print("STAGE25_SNAPSHOTS",json.dumps({"bir":report["bir_snapshot"],"profiles":report["profiles"],"active_archived_payloads":archived}),flush=True)
    # Real collectors and old operational schema; no production DB or Telegram.
    op=[]
    for label,reader in [("reference",old),("split",new)]:
        c=dbopen(root/("operational-"+label+".sqlite"))
        c.executescript(Path("schema.sql").read_text())
        d=DB(c);op.append(d)
        radar_main.history_db=lambda reader=reader:reader
        with contextlib.redirect_stdout(io.StringIO()):
            assert asyncio.run(radar_main.collect_bir(d,force=True))
            for p in profiles:
                asyncio.run(radar_main.collect_kufar(d,{"id":p["profile_id"]}))
        assert c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    for t in ("bir_objects","bir_versions","kufar_ads","kufar_versions","state"):
        assert digest(op[0].conn,t)==digest(op[1].conn,t),t
    report["operational_collectors"]={"bir":count(op[1].conn,"bir_objects"),"kufar":count(op[1].conn,"kufar_ads")}
    # Actual matching and audit functions, including the user-approved floor-independent first filter.
    sample=[x for x in sample if x.rooms is not None and x.area is not None and x.price_eur is not None]
    sessions=[AuditSession(d,[x.ad_id for x in sample]) for d in op]
    verdicts=Counter()
    for x in sample:
        a,b=[session.audit(x) for session in sessions]
        assert a==b,"Audit changed"
        verdicts[b["status"]]+=1
        for session,result in zip(sessions,(a,b)):session.sync(x,result)
    for s in sessions:s.flush()
    for t in ("events","matches"):
        assert digest(op[0].conn,t)==digest(op[1].conn,t),t
    rows=[radar_main.summary_rows(d) for d in op]
    assert compare_rows(*rows)
    assert radar_main.current_violations_messages_html(rows[0])==radar_main.current_violations_messages_html(rows[1])
    k=KufarListing("stage25-control","https://example.invalid","11093294",price_eur=56459,area=48.6,rooms=1,floor=2,address="test A")
    b=BirListing("stage25-bir",price_fast_eur=56459,area=48.63,rooms=1,floor=9,official_address="test B")
    assert inventory_first_match(k,[b]) is b
    sessions[1].candidates=[b]
    verdict=sessions[1].audit(k)
    assert verdict["status"]=="OK" and not verdict["mismatches"]
    report["audit"]={"real_cases":len(sample),"statuses":dict(verdicts),"summary_rows":len(rows[1]),"floor_independent_control":True}
    print("STAGE25_AUDIT",json.dumps(report["audit"]),flush=True)
    # Independent old price-alert detector vs split detector for all time windows.
    old_sql=Path("notifications/price_alerts.py").read_text().split('rows = db.query("""',1)[1].split('"""',1)[0].replace("julianday('now')","julianday(?)")
    report["price_alert_windows"]={}
    for hours in (1,24,168):
        since=(clock-timedelta(hours=hours)).isoformat()
        a=old.query(old_sql,[since,since,since,clock.isoformat(),clock.isoformat()])
        b=read_changed_matches(dbs["ads"],dbs["bir"],dbs["bridge"],since,clock.isoformat())
        assert compare_rows(a,b),"Price alert results differ"
        report["price_alert_windows"][str(hours)]=len(b)
    print("STAGE25_ALERTS",json.dumps(report["price_alert_windows"]),flush=True)
    # Real queue delivery through a fake transport only. Hold state until no pending match.
    class FakeTelegram:
        def __init__(self):self.sent=0
        def send(self,*a,**k):self.sent+=1;return {"ok":True}
    fake=FakeTelegram()
    owner=op[1];owner.set_state("telegram_chat_id","stage25-isolated")
    dbs["shared"].execute("INSERT INTO service_state(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",["price_alerts_last_checked",(clock-timedelta(hours=24)).isoformat(),clock.isoformat()])
    with contextlib.redirect_stdout(io.StringIO()):
        result=alerts.main(owner_db=owner,ads_db=dbs["ads"],bir_db=dbs["bir"],bridge_db=dbs["bridge"],shared_db=dbs["shared"],telegram_factory=lambda:fake,clock=clock)
    assert fake.sent==result["sent"]
    report["fake_delivery"]={k:result[k] for k in ("checked","queued","sent","quiet_hours")}
    # A quiet historical snapshot legitimately yielded no fresh price alerts.
    # Exercise nonempty results using real matched records in disposable copies.
    # No identifiers, personal data or notification text leave the runner.
    chosen=old.query("""
        SELECT k.ad_id,p.proposed_bir_id AS bir_id,k.price_eur,
               json_extract(b.detail_json,'$.Rassrochka10_cena') AS bir_price
        FROM kufar_ads_live k
        JOIN kufar_match_proposals p ON p.ad_id=k.ad_id
        JOIN bir_objects b ON b.id=p.proposed_bir_id
        LEFT JOIN kufar_reference_snapshot r ON r.ad_id=k.ad_id
        WHERE k.present=1 AND b.present=1 AND p.level='ADDRESS_UNIQUE'
          AND (r.bir_id IS NULL OR r.bir_id=p.proposed_bir_id)
          AND json_extract(b.detail_json,'$.Rassrochka10_cena')>100
          AND json_extract(b.detail_json,'$.status')='Свободен'
          AND json_type(k.raw_json,'$._radar_raw_ref') IS NULL
          AND k.price_eur>0
        ORDER BY k.ad_id LIMIT 3
    """)
    assert len(chosen)==3,"Need three genuine matches for nonempty price replay"
    # Daytime clock on the same backup date, plus controlled freshness.
    dayclock=clock.replace(hour=9,minute=0,second=0,microsecond=0)
    stamp=(dayclock-timedelta(minutes=1)).isoformat()
    since=(dayclock-timedelta(minutes=2)).isoformat()
    for item,delta in zip(chosen,(-100,0,100)):
        aid,bid=item["ad_id"],item["bir_id"]
        price=float(item["bir_price"])+delta
        for d in (old,dbs["ads"]):
            d.execute("UPDATE kufar_ads_live SET price_eur=?,observed_at=? WHERE ad_id=?",[price,stamp,aid])
            d.execute("INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)",
                      [aid,stamp,"field_changed","price_eur",str(item["price_eur"]),str(price),"stage25-controlled"])
        for d in (old,dbs["bir"]):
            d.execute("UPDATE bir_objects SET detail_fetched_at=? WHERE id=?",[stamp,bid])
        for d in (old,dbs["bridge"]):
            d.execute("DELETE FROM kufar_price_alert_state WHERE ad_id=?",[aid])
    expected=old.query(old_sql,[since,since,since,dayclock.isoformat(),dayclock.isoformat()])
    got=read_changed_matches(dbs["ads"],dbs["bir"],dbs["bridge"],since,dayclock.isoformat())
    assert compare_rows(expected,got),"Nonempty real-record replay differs"
    wanted={x["ad_id"] for x in chosen}
    statuses={r["ad_id"]:r["review_status"] for r in got if r["ad_id"] in wanted}
    assert [statuses[x["ad_id"]] for x in chosen]==["PRICE_REVIEW","NO_PRICE_GAP","PRICE_HIGHER"]
    # Preserve the copied historical queue: mark its existing pending rows as
    # already handled in this disposable scenario, so fake delivery only tests
    # the new controlled events. Never send or modify any production message.
    dbs["bridge"].execute("UPDATE kufar_price_alert_queue SET status='sent' WHERE status='pending'")
    dbs["shared"].execute("UPDATE service_state SET value=? WHERE key='price_alerts_last_checked'",[since])
    fake2=FakeTelegram()
    kw=dict(owner_db=owner,ads_db=dbs["ads"],bir_db=dbs["bir"],bridge_db=dbs["bridge"],shared_db=dbs["shared"],telegram_factory=lambda:fake2,clock=dayclock)
    with contextlib.redirect_stdout(io.StringIO()):
        r1=alerts.main(**kw)
        # Rewind only the test watermark; identical state must not queue duplicates.
        dbs["shared"].execute("UPDATE service_state SET value=? WHERE key='price_alerts_last_checked'",[since])
        r2=alerts.main(**kw)
    assert r1["queued"]>=1 and r1["sent"]>=1
    assert r2["queued"]==0 and r2["sent"]==0
    assert dbs["bridge"].query("SELECT COUNT(*) AS n FROM kufar_price_alert_queue WHERE ad_id=? AND kufar_eur=? AND bir_eur=? AND status='sent'",
        [chosen[0]["ad_id"],alerts.whole(float(chosen[0]["bir_price"])-100),alerts.whole(chosen[0]["bir_price"])])[0]["n"]>=1
    report["controlled_real_price_replay"]={"matched_rows":len(got),"controlled_rows":3,"statuses":["PRICE_REVIEW","NO_PRICE_GAP","PRICE_HIGHER"],"queued":r1["queued"],"mock_delivered":r1["sent"],"duplicate_queued":r2["queued"]}
    # Run actual candidate source collectors on the restored physical schemas.
    # All source responses are simulated; no network or production credentials.
    import subprocess
    for conn in conns.values():conn.commit()
    completed=subprocess.run(["node","rehearsal/stage25/collectors-real-schema.mjs",str(root),clock.isoformat()],capture_output=True,text=True)
    if completed.returncode:
        # Keep test diagnostics but never print source records or payloads.
        print(completed.stderr[-4000:],flush=True)
        raise RuntimeError("Real-schema collector rehearsal failed")
    collector_lines=[line for line in completed.stdout.splitlines() if line.startswith("STAGE25_COLLECTORS ")]
    assert len(collector_lines)==1
    report["actual_source_collectors"]=json.loads(collector_lines[0].split(" ",1)[1])
    print(collector_lines[0],flush=True)
    report["real_telegram_messages"]=0
    print("STAGE25_RESULT",json.dumps(report,ensure_ascii=False,sort_keys=True),flush=True)
