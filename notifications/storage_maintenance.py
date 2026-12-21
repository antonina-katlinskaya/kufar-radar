"""Quota-bounded maintenance of unlinked provisional market profiles only.
Never delete ads, verified profiles, linked profiles, or archive payloads.
The existing nightly job is the only automatic caller.
"""
import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone

REPO = "antonina-katlinskaya/kufar-radar"
DATABASE = "d8dd0219-8070-4f48-980d-312eba26209e"
DEPLOYED = "2026-12-15T07:36:34.642425Z"
MARKER = "retention_orphans_utc_day"
REFERENCE_TABLES = (
    "kufar_ads_live", "kufar_bridge_seen_state", "kufar_bridge_state",
    "kufar_employee_profile_map", "kufar_import_scans",
    "kufar_profile_cycle_seen", "kufar_reference_snapshot",
)
MAX_ROWS = 10_000
READ_ALLOWANCE = 300_000
READ_RESERVE = 250_000
WRITE_RESERVE = 10_000
GRAPHQL = """query($accountTag: string!, $start: Time!, $end: Time!) {
 viewer { accounts(filter:{accountTag:$accountTag}) {
 d1AnalyticsAdaptiveGroups(limit:100,filter:{datetime_geq:$start,datetime_leq:$end}) {
 dimensions { databaseId } sum { rowsRead rowsWritten }
 } } } }"""

def iso(t):
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

def orphan_sql():
    guards = " AND ".join(
        f"profile_id NOT IN (SELECT profile_id FROM {t} WHERE profile_id IS NOT NULL)"
        for t in REFERENCE_TABLES
    )
    return ("DELETE FROM kufar_profiles WHERE source='market_discovery' AND profile_id IN ("
            "SELECT profile_id FROM kufar_profiles WHERE source='market_discovery' "
            "AND julianday(first_seen)<julianday(?) AND " + guards +
            " ORDER BY profile_id LIMIT ?)")

def archive_schema_sql():
    # Once the compact archive is present, the legacy orphan cleaner must not
    # delete hot-prefix or rehydrated rows without consulting the archive layer.
    return ("SELECT COUNT(*) AS n FROM sqlite_schema WHERE type='table' "
            "AND name IN ('compact_profile_blocks','compact_profile_lookup','compact_profile_buckets')")

def budget(today, previous):
    # Yesterday is a conservative proxy for the rest of today's collectors,
    # not extra quota. Do not infer spare capacity from an early morning alone.
    reads = max(today["reads"], previous["reads"])
    writes = max(today["writes"], previous["writes"])
    if reads + READ_ALLOWANCE + READ_RESERVE > 5_000_000:
        return 0
    return max(0, min(MAX_ROWS, 100_000 - WRITE_RESERVE - writes - 1))

def request(url, token, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json", "Accept": "application/json",
        "User-Agent": "kufar-radar-retention",
    })
    with urllib.request.urlopen(req, timeout=60) as response:
        return json.load(response)

def run():
    def stop(reason):
        print(json.dumps({"maintenance": "skipped", "reason": reason, "rows_deleted": 0}))
    if (os.getenv("GITHUB_REPOSITORY") != REPO or os.getenv("GITHUB_REF") != "refs/heads/main"
        or os.getenv("GITHUB_EVENT_NAME") != "schedule" or os.getenv("GITHUB_RUN_ATTEMPT") != "1"):
        return stop("scheduled production main only")
    required = ("CF_ACCOUNT_ID", "CF_D1_API_TOKEN", "CF_D1_ANALYTICS_TOKEN", "GITHUB_TOKEN")
    if not all(os.getenv(k) for k in required):
        return stop("required quota or backup access unavailable")
    now = datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    account = os.environ["CF_ACCOUNT_ID"]
    def usage(a,b):
        d = request("https://api.cloudflare.com/client/v4/graphql",
                    os.environ["CF_D1_ANALYTICS_TOKEN"],
                    {"query": GRAPHQL, "variables": {"accountTag": account, "start": iso(a), "end": iso(b)}})
        if d.get("errors"):
            raise RuntimeError("quota query failed")
        rows = d["data"]["viewer"]["accounts"][0]["d1AnalyticsAdaptiveGroups"]
        if not rows or len(rows)>=100:
            raise RuntimeError("quota inventory incomplete")
        return {"reads":sum(int(x["sum"]["rowsRead"]) for x in rows),
                "writes":sum(int(x["sum"]["rowsWritten"]) for x in rows)}
    def sql(query, params=()):
        d = request(f"https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{DATABASE}/query",
                    os.environ["CF_D1_API_TOKEN"], {"sql":query,"params":list(params)})
        if not d.get("success") or not d["result"][0].get("success"):
            raise RuntimeError("D1 operation failed")
        return d["result"][0]
    # Never run the legacy deletion path against an archive-enabled database.
    if sql(archive_schema_sql())["results"][0]["n"]>0:
        return stop("profile archive active; legacy orphan cleanup disabled")
    # Require a recent independently verified backup before any deletion.
    backups = request(f"https://api.github.com/repos/{REPO}/actions/workflows/bir-backup-readback-audit.yml/runs?status=success&branch=main&per_page=1",
                      os.environ["GITHUB_TOKEN"])["workflow_runs"]
    if not backups:
        return stop("verified backup unavailable")
    updated = datetime.fromisoformat(backups[0]["updated_at"].replace("Z","+00:00"))
    if not timedelta(0)<=now-updated<=timedelta(hours=48):
        return stop("verified backup stale")
    today=usage(start,now)
    previous=usage(start-timedelta(days=1),start-timedelta(milliseconds=1))
    limit=budget(today,previous)
    if limit<=0:
        return stop("quota reserve")
    state=sql("SELECT last_success_at FROM kufar_bridge_state WHERE profile_id='market'")["results"]
    if len(state)!=1 or datetime.fromisoformat(state[0]["last_success_at"].replace("Z","+00:00"))<=datetime.fromisoformat(DEPLOYED.replace("Z","+00:00")):
        return stop("updated market collector has no successful scan")
    if sql("SELECT count(*) AS n FROM sqlite_schema WHERE name='stage29_baseline_seal'")["results"][0]["n"]!=0:
        return stop("baseline sealed")
    if sql("SELECT count(*) AS n FROM kufar_profiles WHERE enabled=1 AND source='v7_census'")["results"][0]["n"]<=0:
        return stop("verified profiles unavailable")
    day=now.date().isoformat()
    claim=sql("INSERT INTO service_state(key,value,updated_at) VALUES(?,?,?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at "
              "WHERE service_state.value<excluded.value",(MARKER,day,iso(now)))
    if claim["meta"]["changes"]!=1:
        return stop("daily attempt already recorded")
    result=sql(orphan_sql(),(iso(now-timedelta(days=7)),limit))
    m=result["meta"]
    if int(m["changes"])>limit:
        raise RuntimeError("unexpected deletion count")
    print(json.dumps({"maintenance":"orphan_profiles","day":day,"limit":limit,
                      "rows_deleted":m["changes"],"rows_read":m["rows_read"],
                      "rows_written":m["rows_written"],"size_after":m["size_after"],
                      "today_before":today,"previous_day":previous}))

if __name__ == "__main__":
    run()
