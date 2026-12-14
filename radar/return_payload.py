"""Lossless access to the dedicated D1 return store, independent of archive jobs."""
import hashlib,json,re

DATABASE="22db9bf5-7195-46a5-8438-334d9ae51e42"
KEY="_radar_return_sha256"

def sha(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def pointer(raw):
    obj=json.loads(raw)
    if not isinstance(obj,dict) or KEY in obj or "_radar_raw_ref" in obj:
        raise ValueError("Invalid return payload")
    out={KEY:sha(raw)}
    if "category" in obj:out["category"]=obj["category"]
    if "ad_parameters" in obj:
        out["ad_parameters"]=[x for x in obj["ad_parameters"] or []
                              if isinstance(x,dict) and x.get("p") in ("category","year_built")]
    return json.dumps(out,ensure_ascii=False,separators=(",",":"),allow_nan=False)

def resolve(obj,reader=None):
    key=obj[KEY]
    if not isinstance(key,str) or not re.fullmatch("[0-9a-f]{64}",key):
        raise ValueError("Invalid return lookup")
    if reader is None:
        from .d1 import D1
        rows=D1(database_id=DATABASE).query("SELECT payload FROM stage29_payload WHERE sha256=?",[key])
        if len(rows)!=1:raise ValueError("Missing return payload")
        raw=rows[0]["payload"]
    else:raw=reader(key)
    if not isinstance(raw,str) or sha(raw)!=key or json.loads(pointer(raw))!=obj:
        raise ValueError("Return payload integrity failure")
    return raw
