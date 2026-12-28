"""D1 adapter candidate. No entrypoint, scheduling, or automatic production activation."""
import json
import re
from datetime import datetime, timezone
from .radar_raw_storage import RADAR_DATABASE, pointer_info, resolve_pointer

MAX_ROWS = 200
MAX_BYTES = 256 * 1024
READ_CEILING = 4_000_000
WRITE_CEILING = 70_000

PLAN = """WITH plan AS MATERIALIZED (
 SELECT json_extract(value,'$.owner') AS owner, json_extract(value,'$.vid') AS vid,
        json_extract(value,'$.original') AS original, json_extract(value,'$.pointer') AS pointer
 FROM json_each(?)
), eligible AS MATERIALIZED (
 SELECT a.ad_id, a.raw_json AS current,
        CASE WHEN ?=1 THEN p.pointer ELSE p.original END AS old_value,
        CASE WHEN ?=1 THEN p.original ELSE p.pointer END AS new_value
 FROM plan p JOIN kufar_ads a ON a.ad_id=p.owner
 JOIN kufar_versions v ON v.id=p.vid AND v.ad_id=a.ad_id
 WHERE a.active=0 AND v.raw_json=p.original COLLATE BINARY
 AND (?=1 OR v.id=(SELECT id FROM kufar_versions WHERE ad_id=a.ad_id ORDER BY id DESC LIMIT 1))
 AND (a.raw_json=p.original COLLATE BINARY OR a.raw_json=p.pointer COLLATE BINARY)
) """
UPDATE = PLAN + """, ready AS MATERIALIZED (
 SELECT * FROM eligible WHERE (SELECT count(*) FROM eligible)=(SELECT count(*) FROM plan)
)
UPDATE kufar_ads SET raw_json=ready.new_value FROM ready
 WHERE kufar_ads.ad_id=ready.ad_id AND kufar_ads.active=0
 AND kufar_ads.ad_id IN (SELECT ad_id FROM ready)
 AND kufar_ads.raw_json=ready.old_value COLLATE BINARY
 RETURNING ad_id"""
VERIFY = PLAN + """SELECT count(*) AS eligible,
 COALESCE(sum(current=new_value COLLATE BINARY),0) AS verified FROM eligible"""

def encode_plan(items):
    rows=[]; owners=set()
    for owner, vid, original, pointer in items:
        if type(owner) not in (str,int) or (type(owner) is int and abs(owner)>2**53-1) or owner in owners:
            raise ValueError("Invalid or duplicate owner")
        owners.add(owner)
        ref=pointer_info(pointer)
        if ref is None or ref["version_id"]!=vid:
            raise ValueError("Invalid pointer or version")
        resolve_pointer(ref,original)
        if len(pointer.encode())>=len(original.encode()):
            raise ValueError("No byte saving")
        rows.append(dict(owner=owner,vid=vid,original=original,pointer=pointer))
    if not 1<=len(rows)<=MAX_ROWS:
        raise ValueError("Batch size out of range")
    body=json.dumps(rows,ensure_ascii=False,separators=(",",":"))
    if len(body.encode())>MAX_BYTES:
        raise ValueError("Batch exceeds conservative byte limit")
    return body,len(rows)

def partition(items):
    """Bound both row count and JSON parameter size without changing order."""
    group=[]; size=2
    for item in items:
        single,_=encode_plan([item])
        extra=len(single.encode())-2
        if group and (len(group)>=MAX_ROWS or size+extra+1>MAX_BYTES):
            yield group
            group=[];size=2
        size+=extra+bool(group)
        group.append(item)
    if group: yield group

def utc_day():
    return datetime.now(timezone.utc).date().isoformat()

def account_usage(account_id, token):
    """Account-wide UTC day analytics, never a database query."""
    import httpx
    day=utc_day()
    if not re.fullmatch(r"[0-9a-f]{32}",account_id):
        raise ValueError("Invalid Cloudflare account")
    query=("query { viewer { accounts(filter:{accountTag:"+json.dumps(account_id)+
           "}) { d1AnalyticsAdaptiveGroups(limit:1,filter:{date:"+json.dumps(day)+
           "}) { dimensions { date } sum { rowsRead rowsWritten } } } } }")
    with httpx.Client(timeout=20) as client:
        response=client.post("https://api.cloudflare.com/client/v4/graphql",
            headers={"Authorization":"Bearer "+token},
            json={"query":query})
        response.raise_for_status()
        data=response.json()
    if data.get("errors"):
        raise RuntimeError("D1 account analytics unavailable")
    accounts=data["data"]["viewer"]["accounts"]
    if len(accounts)!=1:
        raise RuntimeError("Unexpected account analytics")
    rows=accounts[0]["d1AnalyticsAdaptiveGroups"]
    if len(rows)!=1 or rows[0]["dimensions"]["date"]!=day:
        raise RuntimeError("Missing current-day quota data")
    return day,rows[0]["sum"]["rowsRead"],rows[0]["sum"]["rowsWritten"]

class QuotaGuard:
    """Fail closed. Conservative ceilings and local cumulative reservations.
    Analytics can lag; this is not a guarantee against unrelated concurrent usage.
    """
    def __init__(self, snapshot):
        self.snapshot=snapshot
        self.day=utc_day()
        self.read_reserved=0
        self.write_reserved=0
        self.stopped=False

    def reserve(self,n,reverse=False):
        if self.stopped or utc_day()!=self.day:
            raise RuntimeError("Guard stopped or UTC day changed")
        try:
            day,read,write=self.snapshot()
            if day!=self.day or any(type(x) is not int or x<0 for x in (read,write)):
                raise ValueError("Invalid quota snapshot")
            # Include verification and reserve room for a compensating rollback.
            r,w=200*n+1000,8*n
            if read+self.read_reserved+2*r>READ_CEILING or write+self.write_reserved+2*w>WRITE_CEILING:
                raise RuntimeError("Quota reserve insufficient")
            self.read_reserved+=r; self.write_reserved+=w
            return r,w
        except Exception:
            self.stopped=True
            raise

class D1Dedup:
    """Uses one atomic SQL UPDATE (not a REST multi-statement transaction).
    A conflict produces zero changes to the entire batch.
    """
    def __init__(self,d1,guard):
        if d1.database_id!=RADAR_DATABASE:
            raise ValueError("Wrong database")
        self.d1=d1;self.guard=guard

    def _result(self,sql,params):
        results=self.d1._post({"sql":sql,"params":params})
        if len(results)!=1 or results[0].get("success") is not True:
            raise RuntimeError("Missing or failed D1 result")
        result=results[0]; meta=result.get("meta",{})
        if any(type(meta.get(k)) is not int or meta[k]<0 for k in ("rows_read","rows_written")):
            raise RuntimeError("Missing D1 usage metadata")
        return result["results"],meta

    def run(self,items,reverse=False):
        body,n=encode_plan(items)
        r,w=self.guard.reserve(n,reverse)
        params=[body,int(reverse),int(reverse),int(reverse)]
        try:
            rows,m1=self._result(UPDATE,params)
            verified,m2=self._result(VERIFY,params)
            used_read=m1["rows_read"]+m2["rows_read"]
            used_write=m1["rows_written"]+m2["rows_written"]
            if used_read>r or used_write>w:
                raise RuntimeError("Actual D1 usage exceeded reservation")
            if verified!=[{"eligible":n,"verified":n}] or len(rows)>n:
                raise RuntimeError("Batch conflict or unexpected verification")
            return dict(changed=len(rows),verified=n,rows_read=used_read,rows_written=used_write)
        except Exception as e:
            self.guard.stopped=True
            raise RuntimeError("Batch stopped; reconcile exact state before any retry or rollback") from e
