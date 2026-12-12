"""Replay a full nominal day on real immutable baseline + sparse delta.

No live source/site or Cloudflare access. Metrics are logical row-return/probe
proxies, not D1 billed row visits. The old snapshot is used as the control.
The 96 windows bound historical candidate discovery only; current-state
eligibility is evaluated on the latest saved snapshot, not reconstructed past
inventory. The forecast retains the recent total account baseline.
"""
import contextlib, collections, json, math, os, re, sys, tempfile
from pathlib import Path
from datetime import datetime,timedelta
from rehearsal.stage28.overlay_runtime import LocalDB, Overlay,metadata,values_sql,tomb,APPEND
from rehearsal.stage28.overlay_rpc import open_local,close_local
from rehearsal.stage28.overlay_proof import ordered,compare_rows,key_for
from rehearsal.stage28.cutover_rehearsal import dbopen,groups_for,sequence_map
from rehearsal.stage24.split_reads import read_changed_matches
from rehearsal.stage24.source_snapshot import kufar_interval_minutes
from rehearsal.stage27.verify import database_fingerprint,q

class Meter(LocalDB):
    def __init__(self,c):
        super().__init__(c);self.stats=collections.Counter();self.full_scans=collections.Counter();self.end=None
    def query(self,s,p=None):
        p=list(p or [])
        # Bound only event/proposal discovery queries, not point reads.
        if self.end and re.search(r"\b(?:observed_at|computed_at)\s*>\s*\?",s,re.I) and re.search(r"FROM\s+\"?(?:bir_events|kufar_bridge_events|kufar_match_proposals)\b",s,re.I):
            s=re.sub(r"(\b(observed_at|computed_at)\s*>\s*\?)",r"\1 AND \2 <= ?",s,1,flags=re.I);p.append(self.end)
        plan=[r[3] for r in self.c.execute("EXPLAIN QUERY PLAN "+s,p)]
        rows=super().query(s,p)
        # Model at least one row visit per lookup even if absent, plus returned
        # records. For unindexed scans use the full table count, not output.
        read=max(1,len(rows),len(p))
        for x in plan:
            m=re.match(r"SCAN (\w+)(?: USING .*?)?$",x)
            if m and m[1] not in ("CONSTANT","sqlite_schema") and "USING" not in x:
                name=m[1]
                try:n=self.c.execute("SELECT COUNT(*) FROM "+q(name)).fetchone()[0]
                except Exception:continue
                read=max(read,n);self.full_scans[name]+=1
        self.stats["queries"]+=1;self.stats["rows_returned"]+=len(rows)
        self.stats["read_proxy"]+=read
        self.stats["bytes_returned"]+=len(json.dumps(rows,ensure_ascii=False,default=str).encode())
        return rows
def snap(meters):
    out=collections.Counter()
    for m in meters:out.update(m.stats)
    return dict(out)
def diff(a,b):
    return {k:b.get(k,0)-a.get(k,0) for k in set(a)|set(b)}
def measure(f,meters):
    a=snap(meters);out=f();return out,diff(a,snap(meters))
def seed(a,b,dbs,meta):
    total=0
    for role,ts in groups_for(a).items():
        db=dbs[role].delta.c
        for t in ts:
            m=meta[t];cols,pk=m["cols"],m["pk"];idx=[cols.index(k) for k in pk]
            for change,row in compare_rows(ordered(a,t,pk),ordered(b,t,pk),idx):
                if change=="delete":
                    assert t not in APPEND;db.execute(values_sql(tomb(t),pk),key_for(row,idx))
                else:db.execute(values_sql(t,cols),row)
                total+=1
            if m["seq"] is not None:db.execute("UPDATE sqlite_sequence SET seq=? WHERE name=?",(sequence_map(b)[t],t))
        db.commit()
    assert total==4712
def equivalent(a,b):
    return collections.Counter(json.dumps(x,sort_keys=True,ensure_ascii=False,default=str) for x in a)==collections.Counter(json.dumps(x,sort_keys=True,ensure_ascii=False,default=str) for x in b)
def main():
    assert not os.getenv("CF_D1_API_TOKEN")
    ap,bp=map(Path,sys.argv[1:3])
    with contextlib.closing(dbopen(ap,True)) as a,contextlib.closing(dbopen(bp,True)) as b,tempfile.TemporaryDirectory() as tmp:
        base,dbs=open_local(tmp,ap,create=True);meta=metadata(base);seed(a,b,dbs,meta)
        old=Meter(b);meters=[]
        for d in dbs.values():
            d.base=Meter(base);d.delta=Meter(d.delta.c);meters.extend([d.base,d.delta])
        # Exact profile snapshots and point lookup for each active listing.
        # The latter models the minimum profile collector read path; market
        # pages and retries are not inferred from present-day inventory.
        profile_list=old.query("SELECT profile_id FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id")
        profile_counts=collections.Counter();overlay_total=collections.Counter();legacy_total=collections.Counter()
        for row in profile_list:
            pid=row["profile_id"];frequency=1440//kufar_interval_minutes(pid)
            query="SELECT ad_id,profile_id,url,price_eur,price_byn,area,rooms,floor,address,title,list_time,raw_json FROM kufar_ads_live WHERE profile_id=? AND present=1"
            def legacy():
                rows=old.query(query,[pid]);ids=[r["ad_id"] for r in rows]
                for i in range(0,len(ids),75):
                    part=ids[i:i+75];old.query("SELECT ad_id,profile_id,price_eur,price_byn,area,rooms,floor,address,title,present,raw_json FROM kufar_ads_live WHERE ad_id IN ("+",".join("?" for _ in part)+")",part)
                return rows
            def sparse():
                d=dbs["ads"];d.reset_read_cache();rows=d.query(query,[pid]);ids=[r["ad_id"] for r in rows]
                for i in range(0,len(ids),75):
                    part=ids[i:i+75];d.query("SELECT ad_id,profile_id,price_eur,price_byn,area,rooms,floor,address,title,present,raw_json FROM kufar_ads_live WHERE ad_id IN ("+",".join("?" for _ in part)+")",part)
                return rows
            x,oldm=measure(legacy,[old]);y,newm=measure(sparse,meters)
            assert equivalent(x,y)
            # Verify reverse order too: actual collector checks feed keys first.
            d=dbs["ads"]
            def reverse_order():
                d.reset_read_cache()
                ids=[r["ad_id"] for r in x]
                for i in range(0,len(ids),75):
                    part=ids[i:i+75]
                    sql="SELECT ad_id,profile_id,price_eur,price_byn,area,rooms,floor,address,title,present,raw_json FROM kufar_ads_live WHERE ad_id IN ("+",".join("?" for _ in part)+")"
                    assert equivalent(old.query(sql,part),d.query(sql,part))
                return d.query(query,[pid])
            z,reverse=measure(reverse_order,meters)
            assert equivalent(x,z)
            # Budget the more expensive of the two cold-cache orders.
            if reverse["read_proxy"]>newm["read_proxy"]:newm=reverse
            profile_counts["profile_ticks"]+=frequency;profile_counts["current_ads"]+=len(x)
            for k,v in oldm.items():legacy_total[k]+=v*frequency
            for k,v in newm.items():overlay_total[k]+=v*frequency
        profile={"workload":dict(profile_counts),"legacy":dict(legacy_total),"overlay":dict(overlay_total)}
        # One current inventory read and freshness check per 15-minute scan.
        def bir_old():
            x=old.query("SELECT * FROM bir_objects");old.query("SELECT id FROM bir_excluded")
            old.query("SELECT checked_at FROM bir_scans WHERE status='ok' ORDER BY checked_at DESC LIMIT 1");return x
        def bir_new():
            d=dbs["bir"];d.reset_read_cache();x=d.query("SELECT * FROM bir_objects");d.query("SELECT id FROM bir_excluded")
            d.query("SELECT checked_at FROM bir_scans WHERE status='ok' ORDER BY checked_at DESC LIMIT 1");return x
        x,oldm=measure(bir_old,[old]);y,newm=measure(bir_new,meters);assert equivalent(x,y)
        bir={"objects":len(x),"ticks":96,"legacy":{k:v*96 for k,v in oldm.items()},"overlay":{k:v*96 for k,v in newm.items()}}
        # Read-only candidate detector: same split algorithm applied to the
        # full reference vs the sparse adapter. New tables are empty locally.
        ref=Meter(b)
        class Reference:
            def query(self,s,p=None):
                if re.search(r"\bFROM (pending_proposals|proposal_applied_versions)\b",s):return []
                return ref.query(s,p)
        clock=datetime.fromisoformat(b.execute("SELECT MAX(checked_at) FROM bir_scans WHERE status='ok'").fetchone()[0].replace("Z","+00:00"))
        day=clock.replace(hour=0,minute=0,second=0,microsecond=0)-timedelta(days=1)
        old_before=snap([ref]);new_before=snap(meters)
        candidates=0
        for i in range(96):
            start=day+timedelta(minutes=15*i);end=start+timedelta(minutes=15)
            for d in dbs.values():d.reset_read_cache()
            for m in meters+[ref]:m.end=end.isoformat()
            x=read_changed_matches(Reference(),Reference(),Reference(),start.isoformat(),end.isoformat())
            y=read_changed_matches(dbs["ads"],dbs["bir"],dbs["bridge"],start.isoformat(),end.isoformat())
            assert equivalent(x,y);candidates+=len(y)
        alert={"windows":96,"eligible_rows":candidates,"legacy":diff(old_before,snap([ref])),"overlay":diff(new_before,snap(meters))}
        for m in meters+[ref]:m.end=None
        # Existing old schema may choose bad scan plans. Model only positive
        # differences; never subtract uncertain savings from billed baseline.
        extra=sum(max(0,x["overlay"]["read_proxy"]-x["legacy"]["read_proxy"]) for x in (profile,bir,alert))
        historical=json.loads(Path("rehearsal/stage26/telemetry.json").read_text())
        baseline_r=max(3940145,4708145-1547641);baseline_w=67480
        # Revision rows add at least one physical write per changed batch.
        # Nightly detail probe measured ~1,077 changed rows, 1,075 batches.
        # Conservative write model: use historical event groups and log counts
        # and a full nightly sweep; actual indexed D1 writes may be larger.
        peak=0;counts=[]
        for i in range(7):
            s=day-timedelta(days=i);e=s+timedelta(days=1);p=(s.isoformat(),e.isoformat())
            n=b.execute("SELECT COUNT(*) FROM (SELECT ad_id,scan_id FROM kufar_bridge_events WHERE observed_at>=? AND observed_at<? GROUP BY ad_id,scan_id)",p).fetchone()[0]
            m=b.execute("SELECT COUNT(*) FROM bir_events WHERE observed_at>=? AND observed_at<?",p).fetchone()[0]
            z=b.execute("SELECT COUNT(*) FROM kufar_import_scans WHERE observed_at>=? AND observed_at<?",p).fetchone()[0]
            proposals=b.execute("""SELECT COUNT(*) FROM (SELECT ad_id,scan_id FROM kufar_bridge_events
                WHERE observed_at>=? AND observed_at<? AND
                (event_type IN ('appeared','returned') OR
                (event_type='field_changed' AND field IN ('area','rooms','floor','address','category')))
                GROUP BY ad_id,scan_id)""",p).fetchone()[0]
            counts.append({"date":s.date().isoformat(),"ad_groups":n,"bir_events":m,"scan_logs":z,"proposal_jobs":proposals});peak=max(peak,n+m+z)
        # Count a deliberately pessimistic 8 additional writes per changed
        # group (revision, queue, version, possible tombstone/index overhead),
        # plus two per nightly object. It is not a billed guarantee.
        prior_write_stress=8*peak+2*1049
        # A separate, more granular scenario; not a measured reduction.
        # Queue overhead applies to matching-relevant jobs, not every event.
        # Allow 8 per proposal, 2 per ad/event group, 3 per scan, and the full
        # old nightly allowance until its batch savings are measured.
        extra_w=max(8*x["proposal_jobs"]+2*x["ad_groups"]+2*x["bir_events"]+3*x["scan_logs"] for x in counts)+2*1049
        result={"profile":profile,"bir":bir,"alerts":alert,"daily_historical_changes":counts,"read_overhead_proxy":extra,"write_overhead_scenario":extra_w,"prior_conservative_write_stress":prior_write_stress,"write_model_changed":True,
                "account_baseline_reads":baseline_r,"account_baseline_writes":baseline_w,"projected_reads":baseline_r+extra,"projected_writes":baseline_w+extra_w,
                "daily_limit_read":5000000,"daily_limit_write":100000,"headroom_reserve_read":500000,"headroom_reserve_write":10000,
                "historical_peak_reads":max(x[1] for x in historical["daily"]),
                "full_day_actual_d1_billing_verified":False,"market_and_other_consumers_complete":False,"production_switch_allowed":False,"production_writes":0}
        result["normal_proxy_inside_reserved_budget"]=result["projected_reads"]<=4500000 and result["projected_writes"]<=90000
        result["double_overhead_inside_reserved_budget"]=baseline_r+2*extra<=4500000 and baseline_w+2*extra_w<=90000
        print("STAGE29_QUOTA_REPLAY "+json.dumps(result,sort_keys=True),flush=True)
        close_local(base,dbs)
if __name__=="__main__":main()
