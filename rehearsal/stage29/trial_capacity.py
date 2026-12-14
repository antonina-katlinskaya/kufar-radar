"""Conservative trial admission and rollback-capacity policy.

This policy is a planning reserve, NOT a measured guarantee of D1 page
allocation or a reservation of shared-account quota. A trial may only start
with a separate verified rollback coordinator, independent backup and fence.
"""
from datetime import datetime,timezone
LIMIT=500_000_000
MIN_REMAINING=7_000_000
ROW_OVERHEAD=4_096
MAX_TRIAL_ROWS=500
MAX_TRIAL_BYTES=1_500_000
READ_RESERVE=500_000
WRITE_RESERVE=10_000
ROLLBACK_READ_ALLOWANCE=100_000
ROLLBACK_WRITE_ALLOWANCE=10_000
def check(size,usage,rows=MAX_TRIAL_ROWS,nbytes=MAX_TRIAL_BYTES,*,day=None):
    if type(size) is not int or not 0<size<LIMIT:raise RuntimeError("Unknown or exhausted source capacity")
    if type(rows) is not int or not 0<=rows<=MAX_TRIAL_ROWS or type(nbytes) is not int or not 0<=nbytes<=MAX_TRIAL_BYTES:raise RuntimeError("Trial delta exceeds conservative rollback bound")
    day=day or datetime.now(timezone.utc).date().isoformat()
    if set(usage)!={"date","read","write"} or usage["date"]!=day or any(type(usage[k]) is not int or usage[k]<0 for k in ("read","write")):raise RuntimeError("Missing or stale daily usage")
    # Allow for payload/index/page allocation beyond serialized bytes.
    # Observed 4.29 MB local growth for 10.56 MB historical delta is not a
    # Cloudflare guarantee. This estimate deliberately over-reserves.
    estimated=3*nbytes+ROW_OVERHEAD*rows+1_000_000
    if LIMIT-size-estimated<MIN_REMAINING:raise RuntimeError("Insufficient conservative return-capacity reserve")
    if usage["read"]+ROLLBACK_READ_ALLOWANCE+READ_RESERVE>5_000_000:raise RuntimeError("Insufficient rollback read quota reserve")
    if usage["write"]+ROLLBACK_WRITE_ALLOWANCE+WRITE_RESERVE>100_000:raise RuntimeError("Insufficient rollback write quota reserve")
    return {"baseline_bytes":size,"trial_rows_limit":rows,"trial_serialized_bytes_limit":nbytes,
            "estimated_rollback_growth_bytes":estimated,"estimated_remaining_bytes":LIMIT-size-estimated,
            "read_allowance":ROLLBACK_READ_ALLOWANCE,"write_allowance":ROLLBACK_WRITE_ALLOWANCE,
            "physical_growth_guaranteed":False,"quota_reserved":False,"authorization_to_activate":False}
def before_seal(size,usage,*,day=None):
    # 20,480 bytes of schema growth on the actual schema copy; recheck
    # after seal on D1. Leave eight pages before selecting the cut ID.
    if type(size) is not int or size<=0:raise RuntimeError("Invalid pre-seal size")
    window=trial_window(size+32768,usage,day=day)
    from .trial_meter import check_peak
    check_peak(window["trial_serialized_bytes_limit"],17)
    return window


def trial_window(size,usage,*,day=None):
    # Preserve the row ceiling for broad profile changes. Round down in
    # 50 kB increments so that small file growth does not consume the floor.
    check(size,usage,0,0,day=day)
    available=LIMIT-size-MIN_REMAINING-1_000_000-ROW_OVERHEAD*MAX_TRIAL_ROWS
    nbytes=min(MAX_TRIAL_BYTES,(available//150_000)*50_000)
    if nbytes<50_000:raise RuntimeError("No full-row trial window")
    return check(size,usage,MAX_TRIAL_ROWS,nbytes,day=day)

def night_reserve(rows,now):
    # Last seven complete UTC days, all databases incl. daily jobs and 01:07 Minsk pass.
    from datetime import timedelta
    if not rows or len(rows)!=168:return None
    end=now.replace(hour=0,minute=0,second=0,microsecond=0)
    maxima=[0]*4
    for i,row in enumerate(rows):
        stamp=end-timedelta(hours=168-i)
        if row["dimensions"]["datetimeHour"]!=stamp.strftime("%Y-%m-%dT%H:%M:%SZ"):return None
        n=row["sum"]["rowsWritten"]
        if type(n)!=int or n<0:return None
        if stamp.hour>=20:maxima[stamp.hour-20]=max(maxima[stamp.hour-20],n)
    return max(WRITE_RESERVE,sum(maxima))


def export_budget(usage,hours,now,history=None,*,night_scan=False):
    from statistics import median
    from math import ceil
    from datetime import timedelta
    if len(hours)!=5 or now.date().isoformat()!=usage["date"]:
        raise RuntimeError("Missing five completed usage hours or stale daily report")
    remaining=((now+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0)-now).total_seconds()/3600
    projected={}
    for key in ("rowsRead","rowsWritten"):
        rates=[h[key] for h in hours]
        if any(type(v)!=int or v<0 for v in rates):raise RuntimeError("Invalid hourly usage")
        projected[key]=ceil(median(rates)*remaining)
    reserve=night_reserve(history,now)
    if reserve is not None and 9<=now.hour<20:
        # The pinned Radar gate pauses normal collection 20:00–04:00 UTC.
        # Keep the active five-hour rate until then and a separate overnight envelope.
        projected["rowsWritten"]=ceil(median([h["rowsWritten"] for h in hours])*(remaining-4))+reserve
    # Dec 13 export minute. Keep normal monitoring and rollback separate.
    reads=usage["read"]+600824+ROLLBACK_READ_ALLOWANCE+max(READ_RESERVE,projected["rowsRead"])
    writes=usage["write"]+ROLLBACK_WRITE_ALLOWANCE+max(WRITE_RESERVE,projected["rowsWritten"])
    if night_scan:
        # Extra allowance above the normal export, rollback and overnight
        # reserve, based on today's measured complete 15-minute cohorts
        # (maximum 38,405 reads and 5,575 writes). Do not lower any reserve.
        reads+=100000
        writes+=6000
    if reads>5000000 or writes>100000:
        raise RuntimeError(f"Projected daily D1 use including export and return: {reads} reads, {writes} writes")
    return reads,writes


def forecast_hours(rows,expected,detail):
    if [r["dimensions"]["datetimeHour"] for r in rows]!=expected:raise RuntimeError("Incomplete hourly analytics")
    hours=[dict(r["sum"]) for r in rows]
    # Cloudflare audit: bir-stage29-growth-20261214 created 07:18:49Z,
    # deleted 07:19:38Z. Keep all billed usage and the full read forecast.
    stamp="2026-12-14T07:00:00Z"
    if stamp not in expected or not detail or len(detail)>=100:return hours
    ids=[r["dimensions"]["databaseId"] for r in detail]
    if len(ids)!=len(set(ids)):return hours
    counts=[r["sum"]["rowsWritten"] for r in detail]
    if any(type(v)!=int or v<0 for v in counts):return hours
    target=hours[expected.index(stamp)]
    if sum(counts)!=target["rowsWritten"]:return hours
    drill="b2920091-e888-4288-8e36-d4a01d9b2d65"
    if dict(zip(ids,counts)).get(drill)==13365:
        target["rowsWritten"]-=13365
    return hours


PAUSED_HOUR="2026-12-14T14:00:00Z"

def reconcile_pause(report,expected):
    rows=report["d1AnalyticsAdaptiveGroups"]
    if PAUSED_HOUR not in expected or len(rows)!=4:return rows
    if [r["dimensions"]["datetimeHour"] for r in rows]!=[h for h in expected if h!=PAUSED_HOUR]:
        raise RuntimeError("Unrelated hourly gap")
    if report.get("pause")!=[] or len(report.get("window",[]))!=1:
        raise RuntimeError("Unresolved pause usage")
    totals=report["window"][0]["sum"]
    for k in ("rowsRead","rowsWritten"):
        values=[r["sum"][k] for r in rows]
        if any(type(x) is not int or x<0 for x in [*values,totals[k]]) or sum(values)!=totals[k] or totals[k]==0:
            raise RuntimeError("Inconsistent five-hour usage")
    out=list(rows)
    out.insert(expected.index(PAUSED_HOUR),{"dimensions":{"datetimeHour":PAUSED_HOUR},"sum":{"rowsRead":0,"rowsWritten":0}})
    return out

def before_parking(cut):
    import os,json,re,urllib.request
    from datetime import timedelta
    from .daily_checkpoint import account_usage
    from .prepare_inactive_roles import BINDINGS
    from rehearsal.stage28.d1_overlay_transport import D1Rest
    account=os.environ["CF_ACCOUNT_ID"]
    token=os.environ["CF_D1_ANALYTICS_TOKEN"]
    if not re.fullmatch("[a-f0-9]{32}",account):raise RuntimeError("Invalid account")
    now=datetime.now(timezone.utc)
    end=now.replace(minute=0,second=0,microsecond=0)
    stamp=lambda dt:dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    expected=[stamp(end-timedelta(hours=i)) for i in range(5,0,-1)]
    query=('query {viewer {accounts(filter:{accountTag:"'+account+'"}) {d1AnalyticsAdaptiveGroups('
           'limit:6,orderBy:[datetimeHour_ASC],filter:{datetime_geq:"'+expected[0]+'",datetime_leq:"'
           +stamp(end-timedelta(seconds=1))+'"}) {dimensions {datetimeHour} sum {rowsRead rowsWritten}}}}}')
    if PAUSED_HOUR in expected:
        for alias,start,stop in (("window",expected[0],stamp(end-timedelta(seconds=1))),
                                 ("pause",PAUSED_HOUR,"2026-12-14T14:59:59Z")):
            query=query[:-3]+(" "+alias+':d1AnalyticsAdaptiveGroups(limit:1,filter:{datetime_geq:"'+start+
                              '",datetime_leq:"'+stop+'"}) {sum {rowsRead rowsWritten}}}}}')
    if "2026-12-14T07:00:00Z" in expected:
        query=query[:-3]+(' drill:d1AnalyticsAdaptiveGroups(limit:100,filter:{'
                         'datetime_geq:"2026-12-14T07:00:00Z",datetime_leq:"2026-12-14T07:59:59Z"})'
                         '{dimensions{databaseId} sum{rowsWritten}}}}}')
    if 9<=now.hour<20:
        day=end.replace(hour=0)
        query=query[:-3]+(' week:d1AnalyticsAdaptiveGroups(limit:169,orderBy:[datetimeHour_ASC],filter:{'
                         'datetime_geq:"'+stamp(day-timedelta(days=7))+'",datetime_leq:"'
                         +stamp(day-timedelta(seconds=1))+'"}) {dimensions {datetimeHour} sum {rowsWritten}}}}}')
    request=urllib.request.Request("https://api.cloudflare.com/client/v4/graphql",
        data=json.dumps({"query":query}).encode(),headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"})
    with urllib.request.urlopen(request,timeout=30) as response:report=json.load(response)
    if report.get("errors"):raise RuntimeError("Hourly account analytics unavailable")
    account_report,=report["data"]["viewer"]["accounts"]
    rows=reconcile_pause(account_report,expected)
    hours=forecast_hours(rows,expected,account_report.get("drill"))
    usage=account_usage(account,token)
    export_budget(usage,hours,now,account_report.get("week"),night_scan=os.getenv("STAGE29_OPERATION")=="night-trial")
    b=BINDINGS["baseline"]
    db=D1Rest(account,os.environ["CF_D1_API_TOKEN"],b["id"],readonly=True,expected_name=b["name"],allowed_ids={b["id"]})
    from . import grouped_return as gr
    if gr.active(dict(cut_id=cut)):
        gr.check(db._req("",None)["file_size"]+32768,usage,cfg={"cut_id":cut})
        return
    window=before_seal(db._req("",None)["file_size"],usage)
    if int(cut.split("-")[1])!=window["trial_serialized_bytes_limit"]:
        raise RuntimeError("Trial window changed before parking")


def main():
    import json,os
    from rehearsal.stage29.daily_checkpoint import account_usage
    from rehearsal.stage29.prepare_inactive_roles import BINDINGS
    from rehearsal.stage28.d1_overlay_transport import D1Rest
    if os.getenv("GITHUB_REPOSITORY")!="antonina-katlinskaya/kufar-radar" or os.getenv("STAGE29_TRIAL_PREFLIGHT")!="1":raise RuntimeError("Explicit read-only trial preflight required")
    account=os.environ["CF_ACCOUNT_ID"];token=os.environ["CF_D1_API_TOKEN"]
    b=BINDINGS["baseline"]
    db=D1Rest(account,token,b["id"],readonly=True,expected_name=b["name"],allowed_ids={b["id"]})
    size=db._req("",None)["file_size"]
    usage=account_usage(account,os.environ["CF_D1_ANALYTICS_TOKEN"])
    result=before_seal(size,usage)
    result.update(usage=usage,production_writes=0)
    print("STAGE29_TRIAL_CAPACITY "+json.dumps(result,sort_keys=True),flush=True)
if __name__=="__main__":main()
