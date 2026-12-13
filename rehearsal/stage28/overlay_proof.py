"""Proof of concept only: retain old immutable D1 and write a sparse overlay.

No runtime workers are switched by this experiment. It proves independent
keyed reads, tombstone precedence and complete reconstruction of actual
historical changes without copying every row into the new D1s. Full live
adapter integration and actual account quota verification remain separate.
"""
import contextlib, json, os, sys, tempfile, math
from pathlib import Path
import pysqlite3 as sqlite
from rehearsal.stage28.cutover_rehearsal import dbopen,groups_for,ddl_for,colinfo,sequence_map,set_sequence,statement,quota_plan,table_names
from rehearsal.stage27.verify import database_fingerprint,q

def ordered(db,table,pk):
    return iter(db.execute("SELECT * FROM "+q(table)+" ORDER BY "+",".join(q(x) for x in pk)))
def row_equal(a,b):
    return len(a)==len(b) and all(type(x) is type(y) and x==y for x,y in zip(a,b))
def next_or_none(it):return next(it,None)
def key_for(row,indices):return tuple(row[i] for i in indices)
def compare_rows(left,right,indices):
    """Streaming sorted difference; independently read two physical files."""
    a,b=next_or_none(left),next_or_none(right)
    while a is not None or b is not None:
        ka=key_for(a,indices) if a is not None else None
        kb=key_for(b,indices) if b is not None else None
        if a is not None and (b is None or ka<kb):
            yield "delete",a
            a=next_or_none(left)
        elif b is not None and (a is None or kb<ka):
            yield "insert",b
            b=next_or_none(right)
        else:
            assert ka==kb
            if not row_equal(a,b):yield "update",b
            a,b=next_or_none(left),next_or_none(right)
def tomb_name(t):return "overlay_deleted_"+t
def make_overlay(base,current,path,tables):
    out=dbopen(path);report={}
    for t in tables:
        cols,pk=colinfo(base,t)
        assert colinfo(current,t)==(cols,pk)
        idx=[cols.index(k) for k in pk]
        out.execute(ddl_for(base,"table",t)[0])
        # Copy PK values with their original affinity; composite PK supported.
        info={r[1]:r[2] for r in base.execute("PRAGMA table_info("+q(t)+")")}
        tomb=tomb_name(t)
        out.execute("CREATE TABLE "+q(tomb)+"("+",".join(q(k)+" "+info[k]+" NOT NULL" for k in pk)+", PRIMARY KEY("+",".join(q(k) for k in pk)+")) WITHOUT ROWID")
        counts={"inserted":0,"updated":0,"deleted":0}
        for change,row in compare_rows(ordered(base,t,pk),ordered(current,t,pk),idx):
            if change=="delete":
                out.execute(statement(tomb,pk),key_for(row,idx));counts["deleted"]+=1
            else:
                out.execute(statement(t,cols),row);counts[{"insert":"inserted","update":"updated"}[change]]+=1
        for ddl in ddl_for(base,"index",t):out.execute(ddl)
        set_sequence(out,t,sequence_map(current))
        counts["overlay_rows"]=counts["inserted"]+counts["updated"]
        report[t]=counts
        out.commit()
    assert out.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
    out.close()
    return report
def merged_rows(base,delta,t):
    cols,pk=colinfo(base,t);indices=[cols.index(k) for k in pk]
    old=ordered(base,t,pk);new=ordered(delta,t,pk)
    has_tomb=delta.execute("SELECT 1 FROM sqlite_schema WHERE name=?",(tomb_name(t),)).fetchone()
    if not has_tomb and t not in {"bir_events","bir_scans","kufar_bridge_events","kufar_import_scans","bir_excluded"}:raise RuntimeError("Missing mutable-table tombstones")
    dead=iter(delta.execute("SELECT "+",".join(q(k) for k in pk)+" FROM "+q(tomb_name(t))+" ORDER BY "+",".join(q(k) for k in pk))) if has_tomb else iter(())
    a,b,c=next_or_none(old),next_or_none(new),next_or_none(dead)
    while a is not None or b is not None or c is not None:
        keys=[key_for(x,indices) for x in (a,b) if x is not None]+([tuple(c)] if c is not None else [])
        k=min(keys)
        is_a=a is not None and key_for(a,indices)==k
        is_b=b is not None and key_for(b,indices)==k
        is_c=c is not None and tuple(c)==k
        assert not(is_b and is_c),"Contradictory overlay state"
        if not is_c:
            yield b if is_b else a
        if is_a:a=next_or_none(old)
        if is_b:b=next_or_none(new)
        if is_c:c=next_or_none(dead)
def reconstruct(base,delta_paths,groups,current,target):
    d=dbopen(target)
    for role,ts in groups.items():
        with contextlib.closing(dbopen(delta_paths[role],True)) as overlay:
            for t in ts:
                cols,_=colinfo(base,t)
                d.execute(ddl_for(base,"table",t)[0])
                d.executemany(statement(t,cols),merged_rows(base,overlay,t))
                for ddl in ddl_for(base,"index",t):d.execute(ddl)
                set_sequence(d,t,sequence_map(current))
                for ddl in ddl_for(base,"trigger",t):d.execute(ddl)
                d.commit()
    views=dict(base.execute("SELECT name,sql FROM sqlite_schema WHERE type='view'"))
    for name in sorted(views,key=lambda x:x!="bir_current_residential"):d.execute(views[name])
    d.commit()
    a=database_fingerprint(d);b=database_fingerprint(current)
    assert a==b,"Reconstructed history differs"
    d.close()
    return a
def read_keyed(c,t,column,keys,fields="*"):
    out=[]
    for i in range(0,len(keys),75):
        group=keys[i:i+75]
        if group:out.extend(c.execute("SELECT "+fields+" FROM "+q(t)+" WHERE "+q(column)+" IN ("+",".join("?" for _ in group)+")",group))
    return out
def profile_overlay(base,delta,profile):
    # Explicit independent SQL; no ATTACH or cross-D1 SQL in this read path.
    old=list(base.execute("SELECT * FROM kufar_ads_live WHERE profile_id=? AND present=1",(profile,)))
    new=list(delta.execute("SELECT * FROM kufar_ads_live WHERE profile_id=? AND present=1",(profile,)))
    ids=[r[0] for r in old]
    # An override can be inactive or belong to a different profile, so it
    # MUST suppress the old row even when not returned by the new predicate.
    overrides=read_keyed(delta,"kufar_ads_live","ad_id",ids,"ad_id")
    deleted=read_keyed(delta,tomb_name("kufar_ads_live"),"ad_id",ids,"ad_id")
    blocked={r[0] for r in overrides+deleted}
    merged=[r for r in old if r[0] not in blocked]+new
    assert len({r[0] for r in merged})==len(merged)
    return sorted(merged,key=lambda r:r[0]),{"base_rows":len(old),"overlay_rows":len(new),"override_keys":len(overrides),"tombstones":len(deleted),"extra_point_lookup_keys":len(ids)}
def point_overlay(base,delta,ids):
    new=read_keyed(delta,"kufar_ads_live","ad_id",ids)
    dead=read_keyed(delta,tomb_name("kufar_ads_live"),"ad_id",ids,"ad_id")
    blocked={r[0] for r in new+dead}
    old=read_keyed(base,"kufar_ads_live","ad_id",[i for i in ids if i not in blocked])
    return sorted(new+old,key=lambda r:r[0])
def main():
    assert not os.getenv("CF_D1_API_TOKEN")
    ap,bp=map(Path,sys.argv[1:3])
    with contextlib.closing(dbopen(ap,True)) as a,contextlib.closing(dbopen(bp,True)) as b,tempfile.TemporaryDirectory() as temp:
        root=Path(temp);groups=groups_for(a);assert groups==groups_for(b)
        paths={role:root/(role+".sqlite") for role in groups}
        before=database_fingerprint(a);after=database_fingerprint(b)
        report={}
        for role,ts in groups.items():report.update(make_overlay(a,b,paths[role],ts))
        fp=reconstruct(a,paths,groups,b,root/"combined.sqlite")
        assert fp==after
        overlays=sum(x["overlay_rows"] for x in report.values());tombs=sum(x["deleted"] for x in report.values())
        assert overlays==4712 and tombs==0
        # Exact results for every real monitoring profile and every recorded ad,
        # using independent keyed queries instead of the full reconstruction.
        profile_ids=[r[0] for r in b.execute("SELECT profile_id FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id")]
        assert len(profile_ids)==25
        with contextlib.closing(dbopen(paths["ads"])) as d:
            metrics={};count=0
            for pid in profile_ids:
                rows,m=profile_overlay(a,d,pid)
                expected=list(b.execute("SELECT * FROM kufar_ads_live WHERE profile_id=? AND present=1 ORDER BY ad_id",(pid,)))
                assert rows==expected
                count+=len(rows)
                for k,v in m.items():metrics[k]=metrics.get(k,0)+v
            all_ids=[r[0] for r in b.execute("SELECT ad_id FROM kufar_ads_live ORDER BY ad_id")]
            tested=0
            for i in range(0,len(all_ids),75):
                ids=all_ids[i:i+75]
                assert point_overlay(a,d,ids)==sorted(read_keyed(b,"kufar_ads_live","ad_id",ids),key=lambda r:r[0])
                tested+=len(ids)
            assert tested==46591
            # Deliberately test the three cases most likely to resurrect a
            # stale base listing: disappearance, ownership change, deletion.
            p1,p2=profile_ids[:2]
            oldrows=list(a.execute("SELECT * FROM kufar_ads_live WHERE profile_id=? AND present=1 ORDER BY ad_id LIMIT 20",(p1,)))
            candidates=[r for r in oldrows if not d.execute("SELECT 1 FROM kufar_ads_live WHERE ad_id=?",(r[0],)).fetchone()]
            assert len(candidates)>=3
            cols,_=colinfo(a,"kufar_ads_live")
            row0,row1,row2=map(list,candidates[:3]);ids=[r[0] for r in (row0,row1,row2)]
            row0[cols.index("present")]=0;row1[cols.index("profile_id")]=p2
            d.execute(statement("kufar_ads_live",cols),row0);d.execute(statement("kufar_ads_live",cols),row1)
            d.execute(statement(tomb_name("kufar_ads_live"),["ad_id"]),(row2[0],));d.commit()
            r1,_=profile_overlay(a,d,p1);r2,_=profile_overlay(a,d,p2)
            assert not ({x[0] for x in r1}&set(ids))
            assert row1[0] in {x[0] for x in r2}
            point=point_overlay(a,d,ids);assert {r[0] for r in point}=={row0[0],row1[0]}
        cost=quota_plan(b,{})
        writes=sum((v["overlay_rows"]*(1+cost["tables"][t]["indexes_including_new"]+int(cost["tables"][t]["autoincrement"])))+v["deleted"] for t,v in report.items())
        assert database_fingerprint(a)==before and database_fingerprint(b)==after
        print("STAGE28_OVERLAY_PROOF "+json.dumps({"base_rows":before["rows"],"current_rows":after["rows"],"tables_reconstructed":len(fp["tables"]),"overlay_rows":overlays,"tombstones_in_real_delta":tombs,"avoided_initial_duplicate_rows":before["rows"],"initial_overlay_seeded_data_rows":0,"actual_delta_modeled_copy_writes":writes,"profile_snapshots_verified":len(profile_ids),"profile_active_ads":count,"keyed_ads_verified":tested,"profile_query_returned_rows_proxy":metrics,"disappearance_override_verified":True,"profile_change_override_verified":True,"tombstone_verified":True,"source_snapshots_unchanged":True,"production_writes":0,"runtime_adapter_integrated":False,"limitations":"Proof of data-layer equivalence and exact key/profile lookup; all collector/alert/analytics write paths, concurrent cut, actual D1 quota must be separately verified. No claim production-ready."},sort_keys=True),flush=True)
if __name__=="__main__":main()
