"""Trial-only physical growth guards. Install after finalization while all writers are parked."""
import re
from .trial_capacity import trial_window

# Separate D1 transactions cannot spend another role's reserve.
SHARES = {"ads": (272,72), "bridge": (190,11), "bir": (30,16), "shared": (8,1)}
MATCH_ROWS = 85
MATCH_BYTES = 62000
PREFIX = "stage29_bound_"
METER = "stage29_window"


def ident(name):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*",name):
        raise ValueError("Invalid inventory name")
    return '"'+name+'"'


def charge(cols,alias):
    # Python json.dumps adds spaces after commas/colons. Reserve extra
    # bytes for float formatting, separators and delimiters. Reject blobs.
    fields = []
    floats = []
    for col in cols:
        v = alias+"."+ident(col)
        fields.extend(["'"+col+"'",v])
        floats.append("CASE WHEN typeof("+v+")='real' THEN 32 ELSE 0 END")
    return "(length(CAST(json_object("+",".join(fields)+") AS BLOB))+"+str(len(cols)*2+4)+"+"+"+".join(floats)+")"


def definitions(tables,role=None):
    result = {}
    for table,cols in sorted(tables.items()):
        if not cols or len(cols)>48: raise ValueError("Unexpected trial schema")
        for op in ("INSERT","UPDATE","DELETE"):
            delta = {"INSERT":1,"UPDATE":0,"DELETE":-1}[op]
            plus = "0" if op=="DELETE" else charge(cols,"NEW")
            minus = "0" if op=="INSERT" else charge(cols,"OLD")
            name = PREFIX+op.lower()+"_"+table
            slot = 2 if role=="bridge" and table in ("kufar_match_proposals","overlay_deleted_kufar_match_proposals") else 1
            sql = (f"CREATE TRIGGER {ident(name)} AFTER {op} ON {ident(table)} BEGIN "
                   f"UPDATE {METER} SET n=n+({delta}),b=b+{plus}-{minus} WHERE id={slot}; "
                   "SELECT CASE WHEN changes()<>1 THEN RAISE(ABORT,'Missing trial meter') END; END")
            result[name]=sql
    if role=="ads":
        # One reservation for each admitted job, including updates. Never
        # refund on ack: the bridge still holds the materialized projection.
        for op in ("INSERT","UPDATE"):
            name=PREFIX+op.lower()+"_pending_proposals"
            result[name]=(f"CREATE TRIGGER {ident(name)} AFTER {op} ON pending_proposals BEGIN "
                          f"UPDATE {METER} SET n=n+1,b=b+length(CAST(NEW.payload AS BLOB))+400 WHERE id=2; "
                          "SELECT CASE WHEN changes()<>1 THEN RAISE(ABORT,'Missing proposal reserve') END; END")
    if not 0<len(result)<=96:raise ValueError("Invalid trigger count")
    return result


def inventory(meta,role,append):
    tables={}
    for t,m in meta.items():
        if m["role"]!=role or not m["base"]:continue
        tables[t]=m["cols"]
        if t not in append:tables["overlay_deleted_"+t]=m["pk"]
    return tables


def statements(tables,rows,nbytes,role=None):
    if type(rows)!=int or type(nbytes)!=int or min(rows,nbytes)<1:raise ValueError("Invalid cap")
    # Bound the counter even if a caller omits the application-level check.
    if role=="bridge":
        rows-=MATCH_ROWS
        nbytes-=MATCH_BYTES
        if min(rows,nbytes)<=0:raise ValueError("No room for proposal drain")
    split=role in ("ads","bridge")
    reserve=f" OR (id=2 AND n BETWEEN 0 AND {MATCH_ROWS} AND b BETWEEN 0 AND {MATCH_BYTES})" if split else ""
    ddl=(f"CREATE TABLE {METER}(id INTEGER PRIMARY KEY,n INTEGER NOT NULL,b INTEGER NOT NULL,confirmed INTEGER NOT NULL DEFAULT 0 CHECK(confirmed IN (0,1)),"
         f"CHECK((confirmed=1 AND id IN (1,2) AND n>=0 AND b>=0) OR (id=1 AND n BETWEEN 0 AND {rows} AND b BETWEEN 0 AND {nbytes}){reserve}))")
    seed="(1,0,0),(2,0,0)" if split else "(1,0,0)"
    return [(ddl,[]),(f"INSERT INTO {METER}(id,n,b) VALUES"+seed,[])]+[(sql,[]) for sql in definitions(tables,role).values()]


def plan(meta,size,usage):
    from rehearsal.stage28.overlay_runtime import APPEND
    window=trial_window(size,usage)
    # Empty table envelopes, 64-bit sequences and JSON separators.
    return pinned_plan(meta,window["trial_serialized_bytes_limit"])


def pinned_plan(meta,limit):
    from rehearsal.stage28.overlay_runtime import APPEND
    from .trial_capacity import MAX_TRIAL_BYTES, MAX_TRIAL_ROWS
    if type(limit)!=int or not 50000<=limit<=MAX_TRIAL_BYTES or limit%50000:
        raise ValueError("Invalid sealed payload budget")
    available=limit-256*sum(m["base"] for m in meta.values())
    if sum(x[0] for x in SHARES.values())!=MAX_TRIAL_ROWS or sum(x[1] for x in SHARES.values())!=100:
        raise RuntimeError("Trial allocation mismatch")
    return {r:statements(inventory(meta,r,APPEND),n,available*p//100,r) for r,(n,p) in SHARES.items()}


def readback(db,stmts):
    actual=db.query("SELECT name,sql FROM sqlite_schema WHERE name=? OR name GLOB ? ORDER BY name",[METER,PREFIX+"*"])
    if sorted(x["sql"] for x in actual)!=sorted(s for s,_ in stmts if s.startswith("CREATE ")):
        raise RuntimeError("Trial meter schema differs")
    result=db.query(f"SELECT count(*) AS slots,sum(n) AS n,sum(b) AS b FROM {METER}")
    if result[0]["slots"]!=(2 if "(2,0,0)" in stmts[1][0] else 1):
        raise RuntimeError("Missing trial meter slot")
    return [{"n":result[0]["n"],"b":result[0]["b"]}]


def install(clients,cfg,meta,size,usage,check_exclusive):
    from .d1_cutover_gate import RemoteGate
    from rehearsal.stage28.overlay_runtime import APPEND
    plans=for_cut(meta,cfg)
    limit=int(cfg["cut_id"].split("-")[1])
    from . import grouped_return as gr
    if gr.active(cfg):
        gr.check(size,usage,cfg=cfg)
    elif limit>trial_window(size,usage)["trial_serialized_bytes_limit"]:
        raise RuntimeError("Sealed size exceeds the pinned rollback window")
    check_bir_batch(clients["baseline"],meta,limit,grouped=gr.active(cfg),cfg=cfg)
    expected=({"mode":"legacy","epoch":cfg["epoch"]-1,"closed":1},[])
    gate=RemoteGate(clients["shared"])
    for role,stmts in plans.items():
        db=clients[role]
        if check_exclusive(cfg) is not True or gate.state()!=expected:
            raise RuntimeError("Trial installation lost exclusion")
        if db.query("SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1")!=[dict(role=role,cut_id=cfg["cut_id"],schema_digest=cfg["schema_digest"])]:
            raise RuntimeError("Wrong trial role")
        tables=inventory(meta,role,APPEND)
        probe=" OR ".join("EXISTS(SELECT 1 FROM "+ident(t)+")" for t in tables)
        if db.query("SELECT "+probe+" AS occupied")!=[{"occupied":0}]:
            raise RuntimeError("Cannot meter preexisting data")
        if not db.query("SELECT name FROM sqlite_schema WHERE name=?",[METER]):
            db.batch(stmts)
        if readback(db,stmts)!=[{"n":0,"b":0}]:
            raise RuntimeError("Unexpected initial trial meter")
    if gate.state()!=expected or check_exclusive(cfg) is not True:
        raise RuntimeError("Trial installation not confirmed")
    return plans


def for_cut(meta,cfg):
    from . import grouped_return as gr
    if gr.active(cfg):return gr.plans(meta,cfg)
    match=re.fullmatch(r"trial-([1-9][0-9]{4,6})-[A-Za-z0-9._-]+",cfg["cut_id"])
    if not match:raise ValueError("Missing pinned trial window")
    return pinned_plan(meta,int(match.group(1)))


def require_live_ads_capacity(limit,tables):
    # 2026-12-14 16:08–16:10 UTC. 214 distinct IDs and 214 events.
    # Current cards re-priced by charge(), not a historical payload reconstruction.
    # Count the original rows only. Proposal reservations are separate.
    rows,percent=SHARES["ads"]
    available=(limit-256*tables)*percent//100
    if rows<428 or available<1_004_970+47_563:
        raise RuntimeError(f"Measured Kufar group requires 428 rows and 1052533 bytes; ads has {rows} rows and {available} bytes")


def check_peak(limit,tables):
    # Observed 135 changes on Dec 13, plus 85 queued projections.
    available=limit-256*tables
    if available*SHARES["ads"][1]//100<712803 or SHARES["ads"][0]<270:
        raise RuntimeError("Trial cannot absorb observed advertising peak")
    if MATCH_ROWS<85 or MATCH_BYTES<27798+85*400 or available*SHARES["bridge"][1]//100<=MATCH_BYTES:
        raise RuntimeError("Insufficient proposal reserve")


def check_bir_batch(base,meta,limit,*,grouped=False,cfg=None):
    if not grouped:check_peak(limit,sum(m["base"] for m in meta.values()))
    # Same oldest-first order and cohort size as the unmodified Bir collector.
    cols=meta["bir_objects"]["cols"]
    expression=charge(cols,"x")
    sql=("SELECT count(*) AS n,coalesce(sum("+expression+"),0) AS cost FROM "
         "(SELECT * FROM bir_objects WHERE present=1 ORDER BY coalesce(detail_fetched_at,''),id LIMIT 24) AS x")
    sample=base.query(sql)[0]
    allowed=(limit-256*sum(m["base"] for m in meta.values()))*SHARES["bir"][1]//100
    if grouped:
        from .grouped_return import LIMITS
        allowed=LIMITS["bir"][1]
    if sample["cost"]+4096>allowed:
        raise RuntimeError("Insufficient Bir capacity for one complete detail batch")
    result=dict(rows=sample["n"],projected_bytes=sample["cost"],available_bytes=allowed)
    if grouped:
        from . import grouped_return as gr
        if gr.compact_bir(cfg):
            from .replay_values import sql_size
            cost=sql_size(cols,"x")
            actual=base.query("SELECT count(*) n,coalesce(sum("+cost+"),0) AS cost FROM "
                              "(SELECT * FROM bir_objects WHERE present=1 ORDER BY coalesce(detail_fetched_at,''),id LIMIT 24) AS x")[0]
            if actual["n"]!=sample["n"] or actual["cost"]+4096>gr.BIR_RETURN:
                raise RuntimeError("Insufficient compact Bir capacity for full detail batch")
            result.update(bound_bytes=actual["cost"],bound_limit=gr.BIR_RETURN)
    return result
