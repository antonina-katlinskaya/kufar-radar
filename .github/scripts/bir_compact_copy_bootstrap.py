"""One bounded, real candidate initialization from a verified snapshot.

No production D1 queries or mutations. Account analytics are read-only.
Fails closed on ambiguous native-import state; never retries an import blindly.
"""
import gzip
import hashlib
import itertools
import json
import os
import tempfile
import time
import statistics
import urllib.error
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

import bir_compact_copy_plan as plan

ACCOUNT = "25c0a116485e5071b744b0c84ec068a5"
TARGET = "7a01f5dc-f5f3-4ce7-a341-86f2381f702a"
TARGET_NAME = "bir-compact-copy-20261218"
SOURCE_HASH = "06bb74ccb83cdb7b7ced0264880f24873a0bde952ca94f66d7a0051d44b728a6"
BACKUP_RUN = "50226566119"
TARGET_TABLES = ("kufar_profiles", "kufar_ads_live")
N = 200
WRITE_BUDGET = 3500
READ_BUDGET = 10000
ROOT = "https://api.cloudflare.com/client/v4"
BASE = ROOT+"/accounts/"+ACCOUNT+"/d1/database/"+TARGET

def request(url, token, body=None):
    req=urllib.request.Request(url,data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization":"Bearer "+token,"Content-Type":"application/json","Accept":"application/json","User-Agent":"kufar-radar-retention"})
    try:
        with urllib.request.urlopen(req,timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        raise RuntimeError("Cloudflare HTTP "+str(e.code)) from None

def api(suffix="",body=None):
    out=request(BASE+suffix,os.environ["CF_D1_API_TOKEN"],body)
    if not out.get("success"):
        raise RuntimeError("Candidate D1 request failed")
    return out["result"]

def query(sql, params=()):
    out=api("/query",{"sql":sql,"params":list(params)})
    assert len(out)==1 and out[0]["success"]
    return out[0]

def utcstamp(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")

def dynamic_reserve(days, hour):
    """Reserve for remaining UTC hours using a robust seven-day median.

    The previous second-highest-day rule could reserve more than the entire
    daily allowance, making a guarded pilot impossible even immediately after
    reset. Use the seven-day median for the expected remaining usage, retain
    a fixed safety buffer, and add a second buffer when the observed maximum
    is an exceptional (>2x median) spike. A time-scaled minimum floor remains
    in place. The live quota check still includes actual usage and the pilot's
    explicit read/write budgets, and fails closed on incomplete telemetry.
    """
    if len(days)!=7 or not 0<=hour<24:
        raise RuntimeError("Incomplete reserve history")
    hours=24-hour
    def calculate(values, daily_floor, minimum, buffer):
        ordered=sorted(values)
        if any(not isinstance(v,int) or v<0 for v in ordered):
            raise RuntimeError("Invalid quota history")
        forecast=int(statistics.median(ordered))
        exceptional=ordered[-1]>2*max(forecast,buffer)
        contingency=buffer if exceptional else 0
        floor=max(minimum,(daily_floor*hours+23)//24)
        return max(floor,forecast+buffer+contingency),{
            "median":forecast,"maximum":ordered[-1],
            "buffer":buffer,"spike_contingency":contingency,"floor":floor,
            "forecast_basis":"median_7d"}
    reads,rd=calculate([v[0] for v in days.values()],1_000_000,300_000,300_000)
    writes,wr=calculate([v[1] for v in days.values()],30_000,5_000,5_000)
    return reads,writes,{"remaining_hours_rounded_up":hours,"read_forecast":rd,"write_forecast":wr}

# Explicit opt-in for this one migration; never changes the regular collector budget.
PAID_WINDOW_START = datetime(2026, 12, 22, tzinfo=timezone.utc)
PAID_WINDOW_END = datetime(2027, 1, 21, tzinfo=timezone.utc)
PAID_READ_CAP = 1_000_000_000
PAID_WRITE_CAP = 5_000_000
_paid_usage_cache = None

def paid_window(now):
    return os.getenv("COMPACT_PAID_WINDOW")=="2026-12-22" and PAID_WINDOW_START <= now < PAID_WINDOW_END

def paid_quota(now, usage):
    global _paid_usage_cache
    # Account-wide rolling 31 days, not just candidate consumption. Keep the
    # cap far below included paid usage and include metered in-run consumption.
    if _paid_usage_cache is None or now-_paid_usage_cache[0]>=timedelta(seconds=60):
        groups=usage(now-timedelta(days=31),now)
        hours=[datetime.fromisoformat(g["dimensions"]["datetimeHour"].replace("Z","+00:00")) for g in groups]
        if max(hours)<now.replace(minute=0,second=0,microsecond=0)-timedelta(hours=1):
            raise RuntimeError("Paid quota telemetry stale; no import permitted")
        reads=sum(int(g["sum"]["rowsRead"]) for g in groups)
        writes=sum(int(g["sum"]["rowsWritten"]) for g in groups)
        if reads<0 or writes<0:
            raise RuntimeError("Invalid paid usage")
        _paid_usage_cache=(now,reads,writes)
    _,reads,writes=_paid_usage_cache
    allowed=reads+READ_BUDGET<=PAID_READ_CAP and writes+WRITE_BUDGET<=PAID_WRITE_CAP
    print(json.dumps({"quota_before":{"reads_31d":reads,"writes_31d":writes,"read_cap":PAID_READ_CAP,"write_cap":PAID_WRITE_CAP,"read_budget":READ_BUDGET,"write_budget":WRITE_BUDGET,"reserve_policy":"paid_window_bounded","allowed":allowed}}),flush=True)
    return allowed

def quota():
    now=datetime.now(timezone.utc)
    start=now.replace(hour=0,minute=0,second=0,microsecond=0)
    q="""query($accountTag: string!, $start: Time!, $end: Time!) { viewer { accounts(filter:{accountTag:$accountTag}) { d1AnalyticsAdaptiveGroups(limit:1000,filter:{datetime_geq:$start,datetime_lt:$end}) { dimensions { datetimeHour } sum { rowsRead rowsWritten } } } } }"""
    def usage(a,b):
        for token_name in ("CF_D1_ANALYTICS_TOKEN","CF_D1_API_TOKEN"):
            try:
                d=request(ROOT+"/graphql",os.environ[token_name],{"query":q,"variables":{"accountTag":ACCOUNT,"start":a.isoformat().replace("+00:00","Z"),"end":b.isoformat().replace("+00:00","Z")}})
                if d.get("errors"):
                    # Never print request headers or credentials.
                    print("Quota API error using",token_name, str(d["errors"])[:400],flush=True)
                    continue
                groups=d["data"]["viewer"]["accounts"][0]["d1AnalyticsAdaptiveGroups"]
                if not 0<len(groups)<1000 or len({g["dimensions"]["datetimeHour"] for g in groups})!=len(groups):
                    raise RuntimeError("Quota inventory incomplete")
                return groups
            except (RuntimeError,KeyError,IndexError) as e:
                print("Quota API unavailable using",token_name,type(e).__name__,flush=True)
        raise RuntimeError("No verified quota inventory; no import permitted")
    if paid_window(now):
        return paid_quota(now,usage)
    groups=usage(start,now)
    prior=usage(start-timedelta(days=7),start)
    days={}
    for g in prior:
        h=datetime.fromisoformat(g["dimensions"]["datetimeHour"].replace("Z","+00:00"))
        totals=days.setdefault(h.date(),[0,0])
        if h.hour>=now.hour:
            totals[0]+=g["sum"]["rowsRead"];totals[1]+=g["sum"]["rowsWritten"]
    expected_days={(start-timedelta(days=i)).date() for i in range(1,8)}
    if set(days)!=expected_days:
        raise RuntimeError("Quota history missing days")
    current_hours=[datetime.fromisoformat(g["dimensions"]["datetimeHour"].replace("Z","+00:00")) for g in groups]
    if max(current_hours)<now.replace(minute=0,second=0,microsecond=0)-timedelta(hours=1):
        raise RuntimeError("Quota telemetry stale; no import permitted")
    reserve_reads,reserve_writes,forecast=dynamic_reserve(days,now.hour)
    reads=sum(g["sum"]["rowsRead"] for g in groups)
    writes=sum(g["sum"]["rowsWritten"] for g in groups)
    allowed=reads+reserve_reads+READ_BUDGET<=5_000_000 and writes+reserve_writes+WRITE_BUDGET<=100_000
    print(json.dumps({"quota_before":{"reads":reads,"writes":writes,"reserved_reads":reserve_reads,"reserved_writes":reserve_writes,"reserve_policy":"median_7d_v2","forecast":forecast,"write_budget":WRITE_BUDGET,"read_budget":READ_BUDGET,"allowed":allowed}}),flush=True)
    return allowed

def sha(data):
    return hashlib.sha256(data).hexdigest()

def sql_bytes(lines):
    return (";\n".join(x.rstrip().rstrip(";") for x in lines)+";\n").encode()

def snapshot_stats(db):
    profiles=list(db.execute("""
    WITH refs AS (SELECT profile_id,MAX(CASE WHEN present=1 THEN 1 ELSE 0 END) active
                   FROM kufar_ads_live GROUP BY profile_id),
         bridge AS (SELECT DISTINCT profile_id FROM kufar_bridge_state)
    SELECT p.source,p.enabled,COUNT(*),
           SUM(CASE WHEN refs.profile_id IS NOT NULL THEN 1 ELSE 0 END),
           SUM(COALESCE(refs.active,0)),
           SUM(CASE WHEN bridge.profile_id IS NOT NULL THEN 1 ELSE 0 END)
    FROM kufar_profiles p
    LEFT JOIN refs ON refs.profile_id=p.profile_id
    LEFT JOIN bridge ON bridge.profile_id=p.profile_id
    GROUP BY p.source,p.enabled ORDER BY COUNT(*) DESC
    """))
    info={}
    for table in TARGET_TABLES:
        info[table]=[{"name":r[1],"unique":bool(r[2]),"origin":r[3],"partial":bool(r[4]),
                       "columns":[c[2] for c in db.execute("PRAGMA index_info("+plan.q(r[1])+")")]}
                     for r in db.execute("PRAGMA index_list("+plan.q(table)+")")]
    return {"profile_groups":[dict(zip(("source","enabled","profiles","referenced_by_ads","referenced_by_active_ads","bridge_state"),r)) for r in profiles],
            "indexes":info}

def prepare(source, manifest):
    """Reproduce schema and exact manifest prefixes; no new arbitrary rows."""
    schema=plan.schema(source)
    schema_list=[(t,n,table,ddl) for t,n,table,ddl in schema if t=="table"]
    index_list=[(t,n,table,ddl) for t,n,table,ddl in schema if t=="index" and ddl]
    assert not any(list(source.execute("PRAGMA foreign_key_list("+plan.q(n)+")")) for _,n,_,_ in schema_list)
    ddl_items=schema_list+index_list
    prepared=[]
    ddl_parts=[x for x in manifest["parts"] if x["stage"] in ("schema","empty_index")]
    assert len(ddl_parts)==len(ddl_items)
    for part,(typ,n,table,ddl) in zip(ddl_parts,ddl_items):
        assert part["sha256"]==sha(sql_bytes([ddl])) and part["table"]==table
        prepared.append(ddl)
    all_progress=[]
    expected={}
    expected_writes=0
    for table in TARGET_TABLES:
        fields, keys, fingerprints, nidx=plan.shape(source,table)
        part=next(x for x in manifest["parts"] if x["stage"]=="data" and x["table"]==table)
        rows=list(itertools.islice(plan.ordered(source,table,fields,keys),part["rows"]))
        prefix="INSERT INTO "+plan.q(table)+"("+",".join(map(plan.q,fields))+") VALUES("
        lines=[prefix+",".join(plan.literal(v) for v in row)+")" for row in rows]
        assert len(lines)==part["rows"] and sha(sql_bytes(lines))==part["sha256"]
        assert N<len(lines)
        first=lines[:N]
        prepared.extend(first)
        all_progress.append((part["part"],table,part["sha256"],sha(sql_bytes(first)),N,part["rows"]))
        expected[table]=(keys,fingerprints,list(itertools.islice(plan.ordered(source,table,fingerprints,keys),N)))
        expected_writes+=N*(1+nidx)
    # This ledger is candidate-only and must be removed before any future cutover.
    prepared.append("CREATE TABLE bir_compact_copy_progress(part_id INTEGER PRIMARY KEY,table_name TEXT NOT NULL,part_sha256 TEXT NOT NULL,prefix_sha256 TEXT NOT NULL,loaded_rows INTEGER NOT NULL,total_rows INTEGER NOT NULL,source_sha256 TEXT NOT NULL)")
    for row in all_progress:
        prepared.append("INSERT INTO bir_compact_copy_progress VALUES("+",".join(plan.literal(x) for x in (*row,SOURCE_HASH))+")")
    assert all(len((x.rstrip().rstrip(";")+";").encode())<=plan.MAX_SQL_BYTES for x in prepared)
    expected_objects={(t,n,table) for t,n,table,_ in schema if t in ("table","index")}
    expected_objects.add(("table","bir_compact_copy_progress","bir_compact_copy_progress"))
    return sql_bytes(prepared),expected,all_progress,expected_objects,expected_writes

def import_native(sql):
    etag=hashlib.md5(sql).hexdigest()
    init=api("/import",{"action":"init","etag":etag})
    upload=urllib.request.Request(init["upload_url"],data=sql,method="PUT")
    with urllib.request.urlopen(upload,timeout=90) as res:
        assert 200<=res.status<300
        assert res.headers.get("ETag","").strip('"')==etag
    result=api("/import",{"action":"ingest","etag":etag,"filename":init["filename"]})
    for _ in range(90):
        if result.get("status")!="active":break
        time.sleep(2)
        result=api("/import",{"action":"poll","current_bookmark":result["at_bookmark"]})
    if result.get("status")!="complete" or not result.get("success"):
        raise RuntimeError("Native import did not confirm completion; inspect candidate before retry")
    return result["result"]["meta"]

def verify(expected, progress, objects):
    actual={(r["type"],r["name"],r["tbl_name"]) for r in query("SELECT type,name,tbl_name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV' AND type IN ('table','index')")["results"]}
    # Autoindexes are hidden by the same filter on source and candidate.
    assert actual==objects, "Candidate schema/index inventory differs"
    result={}
    meter={"reads":0,"writes":0}
    for table,(keys,fields,rows) in expected.items():
        aliases=[f"c{i}" for i in range(len(fields))]
        sql="SELECT "+",".join(plan.q(col)+" AS "+plan.q(alias) for col,alias in zip(fields,aliases))+" FROM "+plan.q(table)+" ORDER BY "+",".join(map(plan.q,keys))
        actual_rows=[]
        for offset in range(0,len(rows),20):
            check=query(sql+" LIMIT 20 OFFSET ?",(offset,))
            actual_rows.extend(tuple(r[a] for a in aliases) for r in check["results"])
            meta=check.get("meta",{})
            meter["reads"]+=meta.get("rows_read",0);meter["writes"]+=meta.get("rows_written",0)
        assert actual_rows==rows, "Candidate row values or rowids differ: "+table
        assert query("SELECT COUNT(*) AS n FROM "+plan.q(table))["results"]==[{"n":len(rows)}]
        result[table]=len(rows)
    ledger=query("SELECT part_id,table_name,part_sha256,prefix_sha256,loaded_rows,total_rows,source_sha256 FROM bir_compact_copy_progress ORDER BY part_id")["results"]
    keys=("part_id","table_name","part_sha256","prefix_sha256","loaded_rows","total_rows","source_sha256")
    assert [tuple(r[k] for k in keys) for r in ledger]==sorted([(*row,SOURCE_HASH) for row in progress])
    return result,meter

def main():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    assert os.environ["CF_ACCOUNT_ID"]==ACCOUNT
    assert os.environ.get("GITHUB_REPOSITORY")=="antonina-katlinskaya/kufar-radar"
    raw=Path("backup/bir-backup.enc").read_bytes()
    manifest=json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4]==b"BIR1" and sha(raw)==SOURCE_HASH==manifest["encrypted_backup_sha256"]
    assert manifest["backup_run_id"]==BACKUP_RUN and manifest["verified_local_replay"]
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        source=plan.sqlite.connect(str(Path(tmp)/"source.sqlite"))
        source.executescript(dump.decode());del dump
        assert source.execute("PRAGMA integrity_check").fetchone()==("ok",)
        stats=snapshot_stats(source)
        print("SNAPSHOT_STATS",json.dumps(stats),flush=True)
        sql,expected,progress,objects,model=prepare(source,manifest)
        source.close()
    target=api()
    assert target["uuid"]==TARGET and target["name"]==TARGET_NAME
    # Always stop before submitting a second import if any non-internal schema exists.
    actual=query("SELECT name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name!='_cf_KV'")["results"]
    if actual:
        if not any(r["name"]=="bir_compact_copy_progress" for r in actual):
            raise RuntimeError("Candidate not empty and no progress ledger; inspect, do not retry")
        verified,meter=verify(expected,progress,objects)
        report={"status":"already_initialized","verified":verified,"production_writes":0,"candidate_verification_meter":meter,"profile_stats":stats}
    else:
        if not quota():
            report={"status":"quota_stop","verified":False,"candidate_rows_inserted":0,"production_writes":0,"profile_stats":stats}
        else:
            print(json.dumps({"native_import_start":True,"target":TARGET_NAME,"sql_bytes":len(sql),"expected_data_row_and_index_writes":model,"candidate_rows":2*N}),flush=True)
            meta=import_native(sql)
            print("IMPORT_META",json.dumps({k:meta.get(k) for k in ("rows_read","rows_written","size_after","changes")}),flush=True)
            # Report budget breaches even if import already committed. Never continue to next chunk.
            assert meta["rows_written"]<=WRITE_BUDGET and meta["rows_read"]<=READ_BUDGET
            verified,meter=verify(expected,progress,objects)
            report={"status":"candidate_bootstrap_verified","verified":verified,"native_import_meta":{k:meta.get(k) for k in ("rows_read","rows_written","size_after","changes")},"candidate_verification_meter":meter,"candidate_size":api()["file_size"],"planned_row_and_index_writes":model,"production_writes":0,"profile_stats":stats}
    report["target"]=TARGET_NAME;report["backup_run_id"]=BACKUP_RUN
    Path("compact-bootstrap-report.json").write_text(json.dumps(report,indent=2))
    print(json.dumps(report),flush=True)

if __name__=="__main__":
    main()
