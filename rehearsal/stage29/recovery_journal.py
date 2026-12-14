"""Write-once, content-addressed cutover plans. No credentials or route state."""
import json
from .runtime_entry import canonical,digest,ORIGINAL
from .ads_recovery import DEST
from rehearsal.stage28.d1_overlay_transport import D1Rest

TABLE="stage29_return_parts"
DDL="CREATE TABLE stage29_return_parts(cut TEXT NOT NULL,part INTEGER NOT NULL,body TEXT NOT NULL,PRIMARY KEY(cut,part)) WITHOUT ROWID"
SCHEMA={TABLE:DDL}
for op in ("UPDATE","DELETE"):
    name="stage29_return_no_"+op.lower()
    SCHEMA[name]=f"CREATE TRIGGER {name} BEFORE {op} ON {TABLE} BEGIN SELECT RAISE(ABORT,'immutable return plan'); END"

def require(ok):
    if not ok:raise RuntimeError("Unverified recovery journal")

def connect(account,token):
    d=D1Rest(account,token,DEST,readonly=False,expected_name="bir-stage29-ads-recovery",allowed_ids={DEST})
    d.write_ceiling=256
    return d

def stage(db,cfg,data,expected,guard):
    require(set(data)==ORIGINAL and digest(dict(config=cfg,delta=data))==expected)
    cut=cfg["cut_id"]
    raw=canonical(data).decode()
    pieces=[raw[i:i+24000] for i in range(0,len(raw),24000)]
    require(0<len(pieces)<=180)
    header=canonical(dict(plan=expected,parts=len(pieces),sha256=digest(data))).decode()
    def schema():
        return {x["name"]:x["sql"] for x in db.query("SELECT name,sql FROM sqlite_schema WHERE name GLOB 'stage29_return_*'")}
    def read():
        return {r["part"]:r["body"] for r in db.query("SELECT part,body FROM stage29_return_parts WHERE cut=? ORDER BY part",[cut])}
    def put(items):
        guard()
        db.batch([("INSERT INTO stage29_return_parts(cut,part,body) VALUES(?,?,?)",[cut,k,v]) for k,v in items])
    guard()
    if not schema():db.batch([(sql,[]) for sql in SCHEMA.values()])
    require(schema()==SCHEMA)
    prior=read()
    target={**dict(enumerate(pieces)),-1:header}
    require(all(target.get(k)==v for k,v in prior.items()))
    if -1 not in prior:
        missing=[(k,v) for k,v in enumerate(pieces) if k not in prior]
        for i in range(0,len(missing),8):put(missing[i:i+8])
        require(read()==dict(enumerate(pieces)))
        put([(-1,header)])
    stored=read()
    require(stored==target and schema()==SCHEMA)
    restored=json.loads("".join(stored[i] for i in range(len(pieces))))
    require(digest(dict(config=cfg,delta=restored))==expected)
    guard()
    return restored
