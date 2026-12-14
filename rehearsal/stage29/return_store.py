"""Content-addressed live ad payloads for sealed replay. No baseline writes."""
import json
from radar.return_payload import DATABASE,KEY,pointer,resolve,sha
from radar.raw_payload import decode_raw
from .ads_recovery import DEST,ADS,check
from rehearsal.stage28.overlay_runtime import chunks

TABLE="stage29_payload"
DDL={TABLE:"CREATE TABLE stage29_payload(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL) WITHOUT ROWID"}
for action in ("UPDATE","DELETE"):
    name=TABLE+"_no_"+action.lower()
    DDL[name]=f"CREATE TRIGGER {name} BEFORE {action} ON {TABLE} BEGIN SELECT RAISE(ABORT,'immutable payload'); END"

def split(data):
    result,items=[],{}
    for row in data[ADS]["rows"]:
        raw=row["raw_json"]
        obj=json.loads(raw)
        if KEY in obj:raise ValueError("Nested return route")
        if "_radar_raw_ref" in obj:
            result.append(row)
            continue
        ref=pointer(raw)
        if len(ref.encode())>=len(raw.encode()):
            result.append(row)
            continue
        key=sha(raw)
        check(items.setdefault(key,raw)==raw,"Conflicting return payload")
        result.append(dict(row,raw_json=ref))
    return {**data,ADS:{**data[ADS],"rows":result}},items

def load(db,keys):
    out={}
    for part in chunks(sorted(keys),10):
        rows=db.query("SELECT sha256,payload FROM stage29_payload WHERE sha256 IN ("+
                      ",".join("?" for _ in part)+")",part)
        for r in rows:
            check(sha(r["payload"])==r["sha256"],"Invalid stored payload")
            out[r["sha256"]]=r["payload"]
    return out

def persist(db,data,guard,*,verify_only=False):
    check(DATABASE==DEST and db.url.endswith("/database/"+DEST),"Wrong recovery store")
    projected,items=split(data)
    def schema():
        return {r["name"]:r["sql"] for r in db.query("SELECT name,sql FROM sqlite_schema WHERE name GLOB 'stage29_payload*'")}
    guard()
    if not schema() and not verify_only:db.batch([(q,[]) for q in DDL.values()])
    check(schema()==DDL,"Return schema or guards changed")
    old=load(db,items)
    check(all(items[k]==v for k,v in old.items()),"Conflicting payload")
    missing=sorted(items.keys()-old.keys())
    check(not verify_only or not missing,"Missing return records")
    for part in chunks(missing,16):
        guard()
        db.batch([("INSERT INTO stage29_payload(sha256,payload) VALUES(?,?)",[k,items[k]]) for k in part])
    saved=load(db,items) if missing else old
    check(items==saved and schema()==DDL,"Incomplete payload readback")
    for a,b in zip(data[ADS]["rows"],projected[ADS]["rows"],strict=True):
        if a==b:continue
        raw=resolve(json.loads(b["raw_json"]),saved.get)
        check(dict(b,raw_json=raw)==a and decode_raw(b["raw_json"],return_reader=saved.get)==decode_raw(raw),
              "Logical ad changed")
    guard()
    return projected,items

def enabled(cfg):
    # An older admitted session must always use its original byte-exact plan.
    return cfg["cut_id"].split("-",3)[2]=="payload"

def physical(cfg,data):
    return split(data)[0] if enabled(cfg) else data

def verify_before_release(cfg,data,guard):
    if not enabled(cfg):return data
    import os
    from rehearsal.stage28.d1_overlay_transport import D1Rest
    db=D1Rest(os.environ["CF_ACCOUNT_ID"],os.environ["CF_D1_API_TOKEN"],DEST,readonly=True,
              expected_name="bir-stage29-ads-recovery",allowed_ids={DEST})
    result,_=persist(db,data,guard,verify_only=True)
    return result

def recover_offline(blob,expected_sha,private_key,expected_plan):
    """Rebuild logical rows without D1. Caller pins both hashes independently."""
    import gzip
    from rehearsal.stage27.envelope import sha as file_sha,recover
    from .runtime_entry import digest
    from .ads_recovery import EVENTS,fingerprint
    check(file_sha(blob)==expected_sha,"Wrong return asset")
    meta,packed=recover(blob,private_key)
    check(meta.get("kind")=="return-data" and meta.get("plan")==expected_plan,"Wrong recovery cut")
    raw=gzip.decompress(packed)
    check(file_sha(raw)==meta["file_sha256"],"Wrong plaintext digest")
    packet=json.loads(raw)
    restored=packet["projected"]
    items=packet["payloads"]
    used=set()
    for row in restored[ADS]["rows"]:
        ref=json.loads(row["raw_json"])
        if KEY in ref:
            row["raw_json"]=resolve(ref,items.get)
            used.add(ref[KEY])
    check(used==set(items),"Payload inventory mismatch")
    if "config" in packet:
        plan=digest(dict(config=packet["config"],delta=restored))
    else:
        plan=fingerprint({ADS:restored[ADS]["rows"],EVENTS:restored[EVENTS]["rows"],
                          "seq":restored[EVENTS]["seq"]})[0]
    check(plan==expected_plan,"Restored plan differs")
    return restored
