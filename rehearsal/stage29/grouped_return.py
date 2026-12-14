"""Two disjoint replay groups under one sealed source and one combined reserve."""
from . import trial_capacity as cap

ADS=frozenset(("kufar_ads_live","kufar_bridge_events"))
# Original unprojected bytes, including event data. Separate byte account for replay.
LIMITS={"ads":(428,1_145_000),"bridge":(190,137_000),"bir":(30,186_000),"shared":(8,7_000)}
ADS_RETURN=310_000
ENVELOPES=17*256
PHYSICAL=ADS_RETURN+ENVELOPES+sum(b for k,(_,b) in LIMITS.items() if k!="ads")
ROWS=sum(n for n,_ in LIMITS.values())

def active(cfg):
    return cfg["cut_id"].startswith(f"trial-{PHYSICAL}-payload-groups-")

def groups(names):
    names=set(names)
    if not ADS<=names or len(names)!=17:raise RuntimeError("Incomplete grouped replay")
    return (ADS,names-ADS)

def check(size,usage,*,day=None):
    # Reserve both groups BEFORE either write; never double-spend the same headroom.
    a=LIMITS["ads"][0]
    if ENVELOPES+sum(b for n,b in LIMITS.values())>cap.MAX_TRIAL_BYTES:
        raise RuntimeError("Full capture exceeds plan bound")
    cap.check(size,usage,a,ADS_RETURN,day=day)
    reserved=cap.ROW_OVERHEAD*a+3*ADS_RETURN
    return cap.check(size+reserved,usage,ROWS-a,PHYSICAL-ADS_RETURN,day=day)

def verify_parts(data,meta):
    import json
    from .return_store import split
    compact,_=split(data)
    for group in groups(data):
        rows=sum(len(data[t]["rows"])+len(data[t]["deleted"]) for t in group)
        size=sum(len(json.dumps(compact[t],ensure_ascii=False).encode()) for t in group)
        n,b=(LIMITS["ads"][0],ADS_RETURN+256*len(ADS)) if group==ADS else (ROWS-LIMITS["ads"][0],PHYSICAL-ADS_RETURN-256*len(ADS))
        if rows>min(n,cap.MAX_TRIAL_ROWS) or size>b:raise RuntimeError("Recovery partition over budget")
        if any((meta[t]["role"]=="ads")!=(group==ADS) for t in group):
            raise RuntimeError("Recovery group drift")
    return compact

def remaining(size,usage,rows,nbytes):
    if not 0<=rows<=ROWS or not 0<=nbytes<=PHYSICAL:
        raise RuntimeError("Remaining recovery exceeds both groups")
    extra=max(rows-cap.MAX_TRIAL_ROWS,0)
    return cap.check(size+extra*cap.ROW_OVERHEAD,usage,rows-extra,nbytes)

def projected_cost(alias):
    # Only discount base64 characters of a versioned envelope. Its existing
    # checksum, version and field names more than cover the replacement key.
    raw=alias+".raw_json"
    return (f"CASE WHEN json_extract({raw},'$._radar_raw_v')=1 AND "
            f"length(json_extract({raw},'$._radar_raw_sha256'))=64 AND "
            f"json_type({raw},'$._radar_raw_gzip')='text' AND "
            f"json_type({raw},'$._radar_raw_ref') IS NULL AND "
            f"json_type({raw},'$._radar_return_sha256') IS NULL "
            f"THEN length(json_extract({raw},'$._radar_raw_gzip')) ELSE 0 END")

def plans(meta):
    from . import trial_meter as tm
    from rehearsal.stage28.overlay_runtime import APPEND
    result={}
    for role,(rows,nbytes) in LIMITS.items():
        tables=tm.inventory(meta,role,APPEND)
        stmts=tm.statements(tables,rows,nbytes,role)
        if role=="ads":
            ddl,args=stmts[0]
            ddl=ddl.replace("confirmed INTEGER","saved INTEGER NOT NULL DEFAULT 0 CHECK(saved>=0),confirmed INTEGER")
            ddl=ddl.replace("OR (id=1 AND n BETWEEN",f"OR (id=1 AND b-saved BETWEEN 0 AND {ADS_RETURN} AND n BETWEEN")
            stmts[0]=(ddl,args)
            for i,(sql,args) in enumerate(stmts):
                if ' ON "kufar_ads_live" ' not in sql:continue
                plus="0" if " AFTER DELETE " in sql else projected_cost("NEW")
                minus="0" if " AFTER INSERT " in sql else projected_cost("OLD")
                stmts[i]=(sql.replace(" SET n=n+",f" SET saved=saved+({plus})-({minus}),n=n+"),args)
        result[role]=stmts
    return result

def admission(size,usage,cfg):
    if active(cfg):return check(size,usage)
    return cap.check(size,usage,500,int(cfg["cut_id"].split("-")[1]))
