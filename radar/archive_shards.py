"""Free-tier D1 archive discovery and allocation. No deletion, no billing changes."""
import re
from functools import lru_cache

PREFIX="bir-raw-history-"
FIRST_ID="fdb1168b-6b59-4c78-8986-8b1b68c36929"
FREE_DB_COUNT=10
FREE_TOTAL_BYTES=5_000_000_000
ROLLOVER_BYTES=440_000_000
# Leave one free slot for another operational database, rather than consume
# the whole account for cold payloads.
RESERVED_SLOTS=1
SCHEMA="CREATE TABLE IF NOT EXISTS raw_payloads (sha256 TEXT PRIMARY KEY, payload TEXT NOT NULL, payload_bytes INTEGER NOT NULL, created_at TEXT NOT NULL) WITHOUT ROWID"

def valid_name(name):
    return isinstance(name,str) and re.fullmatch(r"bir-raw-history-(0[1-9]|10)",name) is not None

def inventory(list_page):
    found=[]
    for page in range(1,101):
        response=list_page(page)
        if not response.get("success"):raise RuntimeError("D1 inventory not verified")
        rows=response["result"]
        if not isinstance(rows,list):raise RuntimeError("D1 inventory invalid")
        found.extend(rows)
        info=response.get("result_info") or {}
        if page>=int(info.get("total_pages",1)):break
    else:raise RuntimeError("D1 inventory pagination incomplete")
    if len({x["uuid"] for x in found})!=len(found) or len({x["name"] for x in found})!=len(found):raise RuntimeError("D1 inventory duplicates")
    return found

def choose_archive(databases, batch_bytes):
    """Pure decision: use existing space or return next unused name."""
    if not isinstance(batch_bytes,int) or batch_bytes<0:raise ValueError("Invalid batch size")
    # Conservative reserve includes overflow pages, indexes and metadata.
    reserve=max(2_000_000,4*batch_bytes)
    sizes={d["name"]:int(d["file_size"]) for d in databases}
    if any(size<0 for size in sizes.values()):raise RuntimeError("Unknown D1 size")
    if sum(sizes.values())+reserve>=FREE_TOTAL_BYTES:raise RuntimeError("Free account storage limit approaching; no offload")
    shards=sorted((d for d in databases if valid_name(d["name"])),key=lambda d:d["name"],reverse=True)
    for d in shards:
        if sizes[d["name"]]+reserve<=ROLLOVER_BYTES:
            return d["name"],d["uuid"]
    if len(databases)>=FREE_DB_COUNT-RESERVED_SLOTS:raise RuntimeError("No free archive slot; reserve protected")
    for n in range(1,FREE_DB_COUNT+1):
        name=PREFIX+f"{n:02}"
        if name not in sizes:return name,None
    raise RuntimeError("No unused archive name")

def provision(list_page,create,describe,initialize,batch_bytes):
    all_dbs=inventory(list_page)
    name,dbid=choose_archive(all_dbs,batch_bytes)
    created=False
    if dbid is None:
        # Only the existing serialized offload workflow may create a shard.
        result=create(name)
        if not result.get("success"):raise RuntimeError("New D1 shard creation rejected")
        item=result["result"]
        if item.get("name")!=name:raise RuntimeError("Created unexpected D1 database")
        dbid=item["uuid"];created=True
    item=describe(dbid)
    if item.get("uuid")!=dbid or item.get("name")!=name:raise RuntimeError("Archive identity mismatch")
    if int(item["file_size"])+max(2_000_000,4*batch_bytes)>ROLLOVER_BYTES:raise RuntimeError("Archive capacity changed")
    initialize(dbid,SCHEMA)
    return name,dbid,created

@lru_cache(maxsize=10)
def resolve_archive(name):
    if not valid_name(name):raise ValueError("Invalid archive name")
    import httpx
    from .config import settings
    url=f"https://api.cloudflare.com/client/v4/accounts/{settings.cf_account_id}/d1/database"
    with httpx.Client(timeout=30,headers={"Authorization":"Bearer "+settings.cf_token}) as client:
        def page(n):
            response=client.get(url,params={"page":n,"per_page":100})
            response.raise_for_status()
            return response.json()
        matches=[d for d in inventory(page) if d["name"]==name]
    if len(matches)!=1:raise RuntimeError("Archive database not found")
    if name==PREFIX+"01" and matches[0]["uuid"]!=FIRST_ID:raise RuntimeError("Legacy archive identity changed")
    return matches[0]["uuid"]
