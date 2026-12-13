"""Trial-only physical growth guards. Install after finalization while all writers are parked."""
import re
from .trial_capacity import trial_window

# Separate D1 transactions cannot spend another role's reserve.
SHARES = {"ads": (290,80), "bridge": (155,11), "bir": (40,8), "shared": (15,1)}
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


def definitions(tables):
    result = {}
    for table,cols in sorted(tables.items()):
        if not cols or len(cols)>48: raise ValueError("Unexpected trial schema")
        for op in ("INSERT","UPDATE","DELETE"):
            delta = {"INSERT":1,"UPDATE":0,"DELETE":-1}[op]
            plus = "0" if op=="DELETE" else charge(cols,"NEW")
            minus = "0" if op=="INSERT" else charge(cols,"OLD")
            name = PREFIX+op.lower()+"_"+table
            sql = (f"CREATE TRIGGER {ident(name)} AFTER {op} ON {ident(table)} BEGIN "
                   f"UPDATE {METER} SET n=n+({delta}),b=b+{plus}-{minus} WHERE id=1; "
                   "SELECT CASE WHEN changes()<>1 THEN RAISE(ABORT,'Missing trial meter') END; END")
            result[name]=sql
    if not 0<len(result)<=96:raise ValueError("Invalid trigger count")
    return result


def inventory(meta,role,append):
    tables={}
    for t,m in meta.items():
        if m["role"]!=role or not m["base"]:continue
        tables[t]=m["cols"]
        if t not in append:tables["overlay_deleted_"+t]=m["pk"]
    return tables


def statements(tables,rows,nbytes):
    if type(rows)!=int or type(nbytes)!=int or min(rows,nbytes)<1:raise ValueError("Invalid cap")
    # Bound the counter even if a caller omits the application-level check.
    ddl=(f"CREATE TABLE {METER}(id INTEGER PRIMARY KEY CHECK(id=1),"
         f"n INTEGER NOT NULL CHECK(n BETWEEN 0 AND {rows}),"
         f"b INTEGER NOT NULL CHECK(b BETWEEN 0 AND {nbytes}))")
    return [(ddl,[]),(f"INSERT INTO {METER} VALUES(1,0,0)",[])]+[(sql,[]) for sql in definitions(tables).values()]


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
    return {r:statements(inventory(meta,r,APPEND),n,available*p//100) for r,(n,p) in SHARES.items()}


def readback(db,stmts):
    actual=db.query("SELECT name,sql FROM sqlite_schema WHERE name=? OR name GLOB ? ORDER BY name",[METER,PREFIX+"*"])
    if sorted(x["sql"] for x in actual)!=sorted(s for s,_ in stmts if s.startswith("CREATE ")):
        raise RuntimeError("Trial meter schema differs")
    return db.query(f"SELECT n,b FROM {METER} WHERE id=1")


def install(clients,cfg,meta,size,usage,check_exclusive):
    from .d1_cutover_gate import RemoteGate
    from rehearsal.stage28.overlay_runtime import APPEND
    plans=plan(meta,size,usage)
    if plans!=for_cut(meta,cfg):
        raise RuntimeError("Recalculate pinned window before installation")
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
    match=re.fullmatch(r"trial-([1-9][0-9]{4,6})-[A-Za-z0-9._-]+",cfg["cut_id"])
    if not match:raise ValueError("Missing pinned trial window")
    return pinned_plan(meta,int(match.group(1)))
