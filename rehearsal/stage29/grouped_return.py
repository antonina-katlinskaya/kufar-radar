"""Two disjoint replay groups under one sealed source and one combined reserve."""
from . import trial_capacity as cap

ADS=frozenset(("kufar_ads_live","kufar_bridge_events"))
# Original unprojected bytes, including event data. Separate byte account for replay.
LIMITS={"ads":(428,1_145_000),"bridge":(190,137_000),"bir":(30,186_000),"shared":(8,7_000)}
ADS_JSON=310_000
ADS_RETURN=220_000
ENVELOPES=17*256
PHYSICAL=ADS_RETURN+ENVELOPES+sum(b for k,(_,b) in LIMITS.items() if k!="ads")
ROWS=sum(n for n,_ in LIMITS.values())
# Keep the original JSON guard and row capacity. Account for the exact
# schema-ordered values separately, as for Kufar; the 3x growth multiplier,
# per-row page allowance and 7 MB reserve remain unchanged.
BIR_RETURN=160_000
PHYSICAL_V2=PHYSICAL-LIMITS["bir"][1]+BIR_RETURN

def compact_bir(cfg):
    return cfg is not None and cfg["cut_id"].startswith(f"trial-{PHYSICAL_V2}-payload-groups-v2-")

def active(cfg):
    return compact_bir(cfg) or cfg["cut_id"].startswith(f"trial-{PHYSICAL}-payload-groups-")

def new_cut(owner):
    return f"trial-{PHYSICAL_V2}-payload-groups-v2-{owner}"

def physical_limit(cfg=None):
    return PHYSICAL_V2 if compact_bir(cfg) else PHYSICAL

def groups(names):
    names=set(names)
    if not ADS<=names or len(names)!=17:raise RuntimeError("Incomplete grouped replay")
    return (ADS,names-ADS)

def check(size,usage,*,day=None,cfg=None):
    # Reserve both groups BEFORE either write; never double-spend the same headroom.
    a=LIMITS["ads"][0]
    if ENVELOPES+sum(b for n,b in LIMITS.values())>cap.MAX_TRIAL_BYTES:
        raise RuntimeError("Full capture exceeds plan bound")
    cap.check(size,usage,a,ADS_RETURN,day=day)
    reserved=cap.ROW_OVERHEAD*a+3*ADS_RETURN
    physical=physical_limit(cfg)
    result=cap.check(size+reserved,usage,ROWS-a,physical-ADS_RETURN,day=day)
    result.update(baseline_bytes=size,trial_rows_limit=ROWS,trial_serialized_bytes_limit=physical,
                  estimated_rollback_growth_bytes=result["estimated_rollback_growth_bytes"]+reserved)
    return result

def verify_parts(data,meta,cfg=None):
    import json
    from .return_store import split
    compact,_=split(data)
    for group in groups(data):
        rows=sum(len(data[t]["rows"])+len(data[t]["deleted"]) for t in group)
        size=sum(len(json.dumps(compact[t],ensure_ascii=False).encode()) for t in group)
        if compact_bir(cfg) and group!=ADS:
            from .replay_values import materialize
            bir={t for t in group if meta[t]["role"]=="bir"}
            if not bir:raise RuntimeError("Missing Bir replay tables")
            bir_rows=sum(len(data[t]["rows"])+len(data[t]["deleted"]) for t in bir)
            bir_bound=sum(materialize(meta[t],compact[t])[1] for t in bir)
            bir_json=sum(len(json.dumps(compact[t],ensure_ascii=False).encode()) for t in bir)
            if bir_rows>LIMITS["bir"][0] or bir_bound>BIR_RETURN or bir_json>LIMITS["bir"][1]+256*len(bir):
                raise RuntimeError("Bir recovery partition over budget")
            size=sum(len(json.dumps(compact[t],ensure_ascii=False).encode()) for t in group-bir)+bir_bound+256*len(bir)
        if group==ADS:
            if size>ADS_JSON+256*len(ADS):raise RuntimeError("Return JSON exceeds bound")
            from .replay_values import materialize
            size=sum(materialize(meta[t],compact[t])[1] for t in ADS)+256*len(ADS)
        n,b=(LIMITS["ads"][0],ADS_RETURN+256*len(ADS)) if group==ADS else (ROWS-LIMITS["ads"][0],physical_limit(cfg)-ADS_RETURN-256*len(ADS))
        if rows>min(n,cap.MAX_TRIAL_ROWS) or size>b:raise RuntimeError("Recovery partition over budget")
        if any((meta[t]["role"]=="ads")!=(group==ADS) for t in group):
            raise RuntimeError("Recovery group drift")
    return compact

def remaining(size,usage,rows,nbytes,cfg=None):
    if not 0<=rows<=ROWS or not 0<=nbytes<=physical_limit(cfg):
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

def plans(meta,cfg=None):
    from . import trial_meter as tm
    from rehearsal.stage28.overlay_runtime import APPEND
    result={}
    for role,(rows,nbytes) in LIMITS.items():
        tables=tm.inventory(meta,role,APPEND)
        stmts=tm.statements(tables,rows,nbytes,role)
        if role=="ads":
            from .replay_values import sql_size
            ddl,args=stmts[0]
            ddl=ddl.replace("confirmed INTEGER","bound_bytes INTEGER NOT NULL DEFAULT 0,saved INTEGER NOT NULL DEFAULT 0 CHECK(saved>=0),confirmed INTEGER")
            ddl=ddl.replace("OR (id=1 AND n BETWEEN",f"OR (id=1 AND b-saved BETWEEN 0 AND {ADS_JSON} AND bound_bytes-saved BETWEEN 0 AND {ADS_RETURN} AND n BETWEEN")
            stmts[0]=(ddl,args)
            for i,(sql,args) in enumerate(stmts):
                table=next((t for t in tables if f' ON "{t}" ' in sql),None)
                if not table:continue
                def cost(alias):
                    if (alias=="NEW" and " AFTER DELETE " in sql) or (alias=="OLD" and " AFTER INSERT " in sql):
                        return "0","0"
                    return sql_size(tables[table],alias),projected_cost(alias) if table=="kufar_ads_live" else "0"
                add,plus=cost("NEW")
                sub,minus=cost("OLD")
                prefix=f" SET bound_bytes=bound_bytes+{add}-{sub},saved=saved+({plus})-({minus}),n=n+"
                if " SET n=n+" not in sql:raise RuntimeError("Changed trigger template")
                stmts[i]=(sql.replace(" SET n=n+",prefix),args)
        if role=="bir" and compact_bir(cfg):
            from .replay_values import sql_size
            ddl,args=stmts[0]
            ddl=ddl.replace("confirmed INTEGER","bound_bytes INTEGER NOT NULL DEFAULT 0 CHECK(bound_bytes>=0),confirmed INTEGER")
            ddl=ddl.replace("OR (id=1 AND n BETWEEN",f"OR (id=1 AND bound_bytes BETWEEN 0 AND {BIR_RETURN} AND n BETWEEN")
            stmts[0]=(ddl,args)
            for i,(sql,args) in enumerate(stmts):
                table=next((t for t in tables if f' ON "{t}" ' in sql),None)
                if not table:continue
                add="0" if " AFTER DELETE " in sql else sql_size(tables[table],"NEW")
                sub="0" if " AFTER INSERT " in sql else sql_size(tables[table],"OLD")
                if " SET n=n+" not in sql:raise RuntimeError("Changed Bir meter trigger template")
                stmts[i]=(sql.replace(" SET n=n+",f" SET bound_bytes=bound_bytes+{add}-{sub},n=n+"),args)
        result[role]=stmts
    return result

def admission(size,usage,cfg):
    if active(cfg):return check(size,usage,cfg=cfg)
    return cap.check(size,usage,500,int(cfg["cut_id"].split("-")[1]))
