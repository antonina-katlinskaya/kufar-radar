"""Verify every record, archived payload, schema and sequence; no network."""
import base64, gzip, hashlib, json, sqlite3, struct
from pathlib import Path
from .envelope import sha

def q(name):return '"'+name.replace('"','""')+'"'
def database_fingerprint(db):
    assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    assert db.execute("PRAGMA foreign_key_check").fetchone() is None
    schema=list(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_stat%' ORDER BY type,name"))
    schema_sha=sha(json.dumps(schema,ensure_ascii=False,separators=(",",":")).encode())
    tables={}
    for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        cols=list(db.execute("PRAGMA table_info("+q(name)+")"))
        pk=[x[1] for x in sorted((x for x in cols if x[5]),key=lambda x:x[5])]
        order=pk or ["rowid"]
        h=hashlib.sha256();n=0
        for row in db.execute("SELECT * FROM "+q(name)+" ORDER BY "+",".join(q(x) for x in order)):
            # Encode types and byte values unambiguously; not just counts.
            for val in row:
                if val is None:typ=b"N";raw=b""
                elif isinstance(val,bytes):typ=b"B";raw=val
                elif isinstance(val,str):typ=b"S";raw=val.encode("utf-8")
                elif isinstance(val,int):typ=b"I";raw=str(val).encode()
                elif isinstance(val,float):typ=b"F";raw=struct.pack(">d",val)
                else:raise TypeError(type(val))
                h.update(typ+struct.pack(">Q",len(raw))+raw)
            n+=1
        tables[name]={"rows":n,"sha256":h.hexdigest()}
    sequences=dict(db.execute("SELECT name,seq FROM sqlite_sequence ORDER BY name")) if db.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone() else {}
    return {"schema_sha256":schema_sha,"tables":tables,"rows":sum(x["rows"] for x in tables.values()),"sequences":sequences}

def unistr(value):
    # SQLite 3.50 introduced unistr; compatibility for older Windows Python.
    if value is None:return None
    i=0;out=[]
    while i<len(value):
        if value[i]!="\\":out.append(value[i]);i+=1;continue
        i+=1
        if i>=len(value):raise ValueError("Invalid unistr escape")
        c=value[i]
        if c=="\\":out.append("\\");i+=1;continue
        width={"u":4,"U":8,"+":6}.get(c,4)
        if c in ("u","U","+"):i+=1
        part=value[i:i+width]
        if len(part)!=width or any(c not in "0123456789abcdefABCDEF" for c in part):raise ValueError("Invalid unistr escape")
        out.append(chr(int(part,16)));i+=width
    return "".join(out)
def restore_sql(compressed,path,sqlite_module=sqlite3):
    path=Path(path)
    if path.exists():raise FileExistsError("Refuse to overwrite restored DB")
    db=sqlite_module.connect(str(path))
    try:
        try:db.execute("SELECT unistr('A')").fetchone()
        except sqlite_module.Error:db.create_function("unistr",1,unistr,deterministic=True)
        db.executescript(gzip.decompress(compressed).decode("utf-8"))
        db.commit()
        return db
    except Exception:db.close();raise
def projection(obj):
    return {"category":obj.get("category"),"ad_parameters":[x for x in (obj.get("ad_parameters") or []) if isinstance(x,dict) and x.get("p") in ("category","year_built")]}
def original_json(payload):
    if not isinstance(payload,str):raise ValueError("Invalid raw payload")
    obj=json.loads(payload)
    if not isinstance(obj,dict):raise ValueError("Invalid raw object")
    if "_radar_raw_ref" in obj:raise ValueError("Nested archive reference")
    if obj.get("_radar_raw_v")==1:
        raw=gzip.decompress(base64.b64decode(obj["_radar_raw_gzip"],validate=True))
        assert sha(raw)==obj["_radar_raw_sha256"]
        original=json.loads(raw)
        assert isinstance(original,dict) and "_radar_raw_ref" not in original and projection(original)==projection(obj)
        return original
    return obj
def verify_packets(packets):
    by_asset={};by_hash={};entries=0
    for meta,compressed in packets:
        packet=json.loads(gzip.decompress(compressed))
        assert packet["v"]==1 and packet["archive"].startswith("bir-raw-history-")
        name=meta["legacy_name"];asset_key=(meta["legacy_tag"],name,meta["legacy_sha256"])
        assert asset_key not in by_asset
        records={}
        for e in packet["entries"]:
            raw=e["payload"].encode()
            assert sha(raw)==e["sha256"]
            obj=original_json(e["payload"])
            ident=(str(e["ad_id"]),e["sha256"])
            records[ident]=obj
            key=(packet["archive"],e["sha256"])
            if key in by_hash:assert by_hash[key]==e["payload"]
            by_hash[key]=e["payload"];entries+=1
        by_asset[asset_key]=(packet["archive"],records)
    archives={}
    for archive in sorted({k[0] for k in by_hash}):
        rows=sorted((h,len(v.encode())) for (a,h),v in by_hash.items() if a==archive)
        archives[archive]={"rows":len(rows),"bytes":sum(n for _,n in rows),"manifest_sha256":sha("".join(f"{h}:{n}\n" for h,n in rows).encode())}
    return by_asset,by_hash,{"packets":len(packets),"entries":entries,"unique_payloads":len(by_hash),"archives":archives}
def verify_payloads(db,by_asset,by_hash):
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if "kufar_ads_live" not in tables:return {"raw_rows":0,"compressed":0,"references":0}
    out={"raw_rows":0,"compressed":0,"references":0}
    for aid,raw in db.execute("SELECT ad_id,raw_json FROM kufar_ads_live"):
        obj=json.loads(raw)
        assert isinstance(obj,dict)
        out["raw_rows"]+=1
        if "_radar_raw_ref" in obj:
            ref=obj["_radar_raw_ref"]
            assert ref["v"]==1
            key=(ref["release"],ref["asset"],ref["packet_sha256"])
            archive,records=by_asset[key]
            assert archive==ref["archive"]
            original=records[(str(aid),ref["sha256"])]
            assert (archive,ref["sha256"]) in by_hash
            assert projection(original)==projection(obj)
            out["references"]+=1
        else:
            original_json(raw)
            out["compressed"]+=obj.get("_radar_raw_v")==1
    return out
