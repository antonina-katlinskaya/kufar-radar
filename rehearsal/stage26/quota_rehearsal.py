"""Stage 26: budget replay on the real encrypted backup restored locally.
Cloudflare telemetry is measured; SQLite plans/steps, forecast and growth are
estimates. No production query, credential, upload, import or deployment.
"""
import json, os, sys, tempfile, math, hashlib
from pathlib import Path
from datetime import datetime, timezone, timedelta
from collections import Counter
import pysqlite3 as sqlite
from rehearsal.stage25.analytics import copy_table
from rehearsal.stage24.schema_additions import ADDITIONS
from rehearsal.stage24.split_reads import read_changed_matches, KEY_INDEX

assert not os.getenv("CF_D1_API_TOKEN")
DATA=json.loads(Path("rehearsal/stage26/telemetry.json").read_text())
LIMIT=DATA["limits"]
def dbopen(path):
    c=sqlite.connect(str(path));c.row_factory=sqlite.Row;return c
def scalar(c,q,p=()):return c.execute(q,p).fetchone()[0]
def bytes_used(c):return scalar(c,"PRAGMA page_size")*scalar(c,"PRAGMA page_count")
def parse(s):return datetime.fromisoformat(s.replace("Z","+00:00"))
def utc(s):return s.astimezone(timezone.utc).isoformat()
def fingerprint(rows):
    return Counter(json.dumps(dict(r),sort_keys=True,ensure_ascii=False,default=str) for r in rows)

class MeasuredDB:
    def __init__(self,c,forced=True):
        self.c=c;self.forced=forced
        self.queries=0;self.returned=0;self.steps=0;self.estimate=0
        self.full_scans=Counter();self.plans=Counter()
        self.max_params=0;self.max_result_bytes=0
    def query(self,sql,params=None):
        params=params or []
        if not self.forced:
            for index in KEY_INDEX.values():sql=sql.replace(" INDEXED BY "+index,"")
        self.max_params=max(self.max_params,len(params))
        assert len(params)<=100
        plan=[r[3] for r in self.c.execute("EXPLAIN QUERY PLAN "+sql,params)]
        for p in plan:
            self.plans[p]+=1
            if p.startswith("SCAN ") and "USING" not in p and "TEMP" not in p:self.full_scans[p]+=1
        steps=[0]
        def progress():
            steps[0]+=1
            return 0
        # Count VM instructions only for the lookup comparison, never call this
        # Cloudflare billed rows.
        self.c.set_progress_handler(progress,10)
        try:rows=[dict(r) for r in self.c.execute(sql,params)]
        finally:self.c.set_progress_handler(None,0)
        self.queries+=1;self.returned+=len(rows);self.steps+=steps[0]*10
        size=len(json.dumps(rows,ensure_ascii=False,default=str).encode())
        self.max_result_bytes=max(self.max_result_bytes,size)
        assert size<50_000_000
        # Deliberately conservative logical read proxy: two visits per bound key
        # and per returned row, plus minimum one. DISTINCT may hide event rows.
        self.estimate+=2*(len(params)+len(rows))+1
        if "SELECT DISTINCT object_id FROM bir_events" in sql:
            self.estimate+=2*scalar(self.c,"SELECT COUNT(*) FROM bir_events WHERE observed_at>?"+(" AND observed_at<=?" if len(params)==2 else ""),params)
        return rows
    def summary(self):
        return dict(queries=self.queries,returned=self.returned,vm_steps_approx=self.steps,logical_read_proxy=self.estimate,full_scans=dict(self.full_scans),max_params=self.max_params,max_result_bytes=self.max_result_bytes)

def key_rows(c,sql,p):
    return [dict(r) for r in c.execute(sql,p)]

def daily_groups(c,day):
    q="""SELECT COUNT(*) FROM (
       SELECT ad_id,scan_id FROM kufar_bridge_events
       WHERE observed_at>=? AND observed_at<?
       AND (event_type IN ('appeared','returned') OR
            (event_type='field_changed' AND field IN ('area','rooms','floor','address','category')))
       GROUP BY ad_id,scan_id)"""
    begin=day.isoformat();end=(day+timedelta(days=1)).isoformat()
    jobs=scalar(c,q,(begin,end))
    all_groups=scalar(c,"SELECT COUNT(*) FROM (SELECT ad_id,scan_id FROM kufar_bridge_events WHERE observed_at>=? AND observed_at<? GROUP BY ad_id,scan_id)",(begin,end))
    bir_scans=scalar(c,"SELECT COUNT(*) FROM bir_scans WHERE checked_at>=? AND checked_at<?",(begin,end))
    kufar_scans=scalar(c,"SELECT COUNT(*) FROM kufar_import_scans WHERE observed_at>=? AND observed_at<?",(begin,end))
    return dict(date=day.date().isoformat(),proposal_jobs=jobs,all_changed_ad_groups=all_groups,bir_scans=bir_scans,kufar_scans=kufar_scans)

src=dbopen(sys.argv[1])
clock=max(parse(scalar(src,"SELECT MAX(checked_at) FROM bir_scans WHERE status='ok'")),parse(scalar(src,"SELECT MAX(last_success_at) FROM kufar_bridge_state")))
report={"production_writes":0,"production_d1_queries":0,"snapshot_clock":utc(clock),"limits":LIMIT}
with tempfile.TemporaryDirectory() as tmp:
    names=[r[0] for r in src.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    groups={"bir":[n for n in names if n.startswith("bir_")],"ads":["kufar_ads_live","kufar_bridge_events"],"bridge":[n for n in names if n.startswith("kufar_") and n not in ("kufar_ads_live","kufar_bridge_events")],"shared":[n for n in names if not n.startswith(("bir_","kufar_"))]}
    assert sorted(sum(groups.values(),[]))==sorted(names)
    conns={role:dbopen(Path(tmp)/(role+".sqlite")) for role in groups}
    sizes={}
    for role,ts in groups.items():
        dest=conns[role]
        for table in ts:
            copy_table(src,dest,table)
        base=bytes_used(dest)
        for ddl in ADDITIONS.get(role,()):dest.execute(ddl)
        dest.commit()
        assert scalar(dest,"PRAGMA integrity_check")=="ok"
        sizes[role]={"base_bytes":base,"with_new_indexes_and_queue_bytes":bytes_used(dest)}
        assert bytes_used(dest)<LIMIT["db_bytes"]
    total_new=sum(x["with_new_indexes_and_queue_bytes"] for x in sizes.values())
    live=sum(x["bytes"] for x in DATA["storage"])
    old_history=next(x["bytes"] for x in DATA["storage"] if x["name"]=="bir-minsk-world-history")
    report["storage"]={"new":sizes,"new_total_bytes":total_new,"live_bytes":live,"overlap_bytes":live+total_new,"after_retiring_old_history_bytes":live-old_history+total_new,"overlap_db_count":len(DATA["storage"])+len(groups),"after_retiring_old_history_db_count":len(DATA["storage"])+len(groups)-1}
    assert report["storage"]["overlap_bytes"]<LIMIT["account_bytes"] and report["storage"]["overlap_db_count"]<=LIMIT["databases"]

    def measured(forced):
        return [MeasuredDB(conns[x],forced=forced) for x in ("ads","bir","bridge")]
    def totals(dbs):
        a=[d.summary() for d in dbs]
        return dict(queries=sum(x["queries"] for x in a),returned=sum(x["returned"] for x in a),vm_steps_approx=sum(x["vm_steps_approx"] for x in a),logical_read_proxy=sum(x["logical_read_proxy"] for x in a),full_scans={k:v for x in a for k,v in x["full_scans"].items()},max_params=max(x["max_params"] for x in a),max_result_bytes=max(x["max_result_bytes"] for x in a))
    comparisons={}
    for hours in (1,24,168):
        since=utc(clock-timedelta(hours=hours))
        old,new=measured(False),measured(True)
        a=read_changed_matches(*old,since,utc(clock))
        b=read_changed_matches(*new,since,utc(clock))
        assert fingerprint(a)==fingerprint(b)
        comparisons[str(hours)]={"rows":len(b),"old":totals(old),"new":totals(new)}
        assert not comparisons[str(hours)]["new"]["full_scans"],comparisons[str(hours)]
    report["keyed_read_comparison"]=comparisons
    # Candidate discovery over the previous full UTC day in nonoverlapping
    # 15-minute windows. read_changed_matches itself uses the current snapshot,
    # so future events must be capped in the adapter for each historical window.
    # This measures current-state replay, not reconstructed past inventory.
    day=clock.replace(hour=0,minute=0,second=0,microsecond=0)-timedelta(days=1)
    class WindowDB(MeasuredDB):
        def __init__(self,c,end):
            super().__init__(c);self.end=end
        def query(self,sql,params=None):
            if "WHERE observed_at > ?" in sql:
                sql=sql.replace("WHERE observed_at > ?","WHERE observed_at > ? AND observed_at <= ?")
                params=[*(params or []),self.end]
            elif "WHERE computed_at > ?" in sql:
                sql=sql.replace("WHERE computed_at > ?","WHERE computed_at > ? AND computed_at <= ?")
                params=[*(params or []),self.end]
            return super().query(sql,params)
    # Override the conservative DISTINCT count to the exact window: we don't
    # want the extra date argument to change production SQL. Proxy above must
    # use a matching predicate for the bounded replay.
    windows=[]
    for i in range(96):
        start=day+timedelta(minutes=15*i);end=start+timedelta(minutes=15)
        dbs=[WindowDB(conns[x],utc(end)) for x in ("ads","bir","bridge")]
        rows=read_changed_matches(*dbs,utc(start),utc(end))
        w=totals(dbs);w["rows"]=len(rows);windows.append(w)
    report["daily_alert_replay"]={k:sum(w[k] for w in windows) for k in ("queries","returned","vm_steps_approx","logical_read_proxy","rows")}
    report["daily_alert_replay"]["windows"]=len(windows)
    report["daily_alert_replay"]["max_params"]=max(w["max_params"] for w in windows)
    report["daily_alert_replay"]["max_result_bytes"]=max(w["max_result_bytes"] for w in windows)

    days=[daily_groups(src,day-timedelta(days=i)) for i in range(7)]
    report["historical_workload"]=days
    peak_jobs=max(x["proposal_jobs"] for x in days)
    peak_scans=max(x["bir_scans"]+x["kufar_scans"] for x in days)
    peak_all=max(x["all_changed_ad_groups"] for x in days)
    # No extra index for the old operational radar; count additional queue
    # insert/delete + PK/order index, applied-version write + PK, conservatively
    # 8 logical/index writes per processed job. Add two per scan for new scan
    # indexes (one for each actual log plus allowance). Allow one reattempt
    # of 10% of jobs; do not assume reduction of existing billed usage.
    projected_jobs=math.ceil(peak_jobs*1.25)
    queue_writes=8*projected_jobs+math.ceil(0.1*projected_jobs)*8
    # Estimate extra reads for queue/mark lookups and scan bookkeeping, plus
    # full additional split-alert replay (old detector already in baseline).
    overhead_reads=30*projected_jobs+2*peak_scans+2*report["daily_alert_replay"]["logical_read_proxy"]
    overhead_writes=queue_writes+2*peak_scans+math.ceil(0.05*peak_all)*8
    # Post-archive baseline: retain all of Dec 11, and for Dec 10 subtract ONLY
    # the identified paused archival scan, not unrelated maintenance.
    raw10=next(x for x in DATA["daily"] if x[0]=="2026-12-10")
    raw11=next(x for x in DATA["daily"] if x[0]=="2026-12-11")
    base_r=max(raw10[1]-DATA["paused_archive_scan"]["estimated_reads"],raw11[1])
    base_w=max(raw10[2],raw11[2])
    report["forecast"]={
        "baseline_reads":base_r,"baseline_writes":base_w,
        "max_observed_proposal_jobs":peak_jobs,"max_observed_all_changed_groups":peak_all,"max_observed_scan_logs":peak_scans,
        "modeled_jobs_with_25pct_margin":projected_jobs,"modeled_extra_reads":overhead_reads,"modeled_extra_writes":overhead_writes,
        "normal_reads":base_r+overhead_reads,"normal_writes":base_w+overhead_writes,
        "stress_reads":base_r+2*overhead_reads,"stress_writes":base_w+2*overhead_writes,
        "worst_historical_reads_without_savings":max(x[1] for x in DATA["daily"])+overhead_reads,
        "limitations":"Logical estimates, not billed D1 rows. Paused archive reduction is sampled estimate; no guarantee that a peak day fits. Existing monitoring frequency unchanged."
    }
    f=report["forecast"]
    f["normal_within_limits"]=f["normal_reads"]<LIMIT["read"] and f["normal_writes"]<LIMIT["write"]
    f["stress_within_limits"]=f["stress_reads"]<LIMIT["read"] and f["stress_writes"]<LIMIT["write"]

    # Check response-size risk on the actual source query shapes. JSON output
    # escape overhead included by serialization, not just blob lengths.
    response={}
    for name,q in [("bir_full","SELECT * FROM bir_objects"),("bir_active","SELECT * FROM bir_objects WHERE present=1")]:
        r=key_rows(src,q,())
        response[name]=len(json.dumps(r,ensure_ascii=False,default=str).encode())
    profiles=key_rows(src,"SELECT profile_id FROM kufar_profiles WHERE enabled=1 AND source='v7_census'",())
    response["largest_profile_snapshot"]=max((len(json.dumps(key_rows(src,"SELECT ad_id,profile_id,url,price_eur,price_byn,area,rooms,floor,address,title,list_time,raw_json FROM kufar_ads_live WHERE profile_id=? AND present=1",[p["profile_id"]]),ensure_ascii=False,default=str).encode()) for p in profiles),default=0)
    response["largest_stored_raw_json_bytes"]=scalar(src,"SELECT MAX(length(CAST(raw_json AS BLOB))) FROM kufar_ads_live")
    report["response_sizes_bytes"]=response
    assert max(response[k] for k in ("bir_full","bir_active","largest_profile_snapshot"))<50_000_000
    assert response["largest_stored_raw_json_bytes"]<2_000_000
    for c in conns.values():c.close()
print("STAGE26_RESULT "+json.dumps(report,ensure_ascii=False,sort_keys=True),flush=True)
