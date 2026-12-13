"""Replay actual matching requests with a cold process per scheduler window.
Do not infer past inventory from current rows or call this D1 billed usage.
"""
def main():
    import collections, contextlib, json, os, sys, tempfile
    from datetime import datetime,timedelta
    from pathlib import Path
    from rehearsal.stage28.overlay_rpc import open_local,close_local
    from rehearsal.stage28.overlay_runtime import Overlay
    from rehearsal.stage28.cutover_rehearsal import dbopen
    from rehearsal.stage28.overlay_runtime import metadata
    from rehearsal.stage29.quota_replay import Meter,seed,equivalent,snap,diff
    assert not os.getenv("CF_D1_API_TOKEN")
    ap,bp=map(Path,sys.argv[1:3])
    with contextlib.closing(dbopen(ap,True)) as a,contextlib.closing(dbopen(bp,True)) as b,tempfile.TemporaryDirectory() as tmp:
        base,dbs=open_local(tmp,ap,create=True);meta=metadata(base);seed(a,b,dbs,meta)
        d=dbs["bir"];d.base=Meter(base);d.delta=Meter(d.delta.c)
        ref=Meter(b);sql=Overlay.BIR_MATCH_SQL
        day=datetime.fromisoformat(b.execute("SELECT MAX(checked_at) FROM bir_scans WHERE status='ok'").fetchone()[0].replace("Z","+00:00")).replace(hour=0,minute=0,second=0,microsecond=0)-timedelta(days=1)
        jobs=0;windows=0;largest=0
        for i in range(96):
            s=day+timedelta(minutes=15*i);e=s+timedelta(minutes=15)
            # One request per observed ad/scan group; use the last saved
            # matching fields for that ad. This is a current-state replay.
            rows=b.execute("""SELECT DISTINCT k.ad_id,e.scan_id,k.rooms,k.floor,k.area
                FROM kufar_bridge_events e JOIN kufar_ads_live k ON k.ad_id=e.ad_id
                WHERE e.observed_at>=? AND e.observed_at<?
                AND (e.event_type IN ('appeared','returned') OR
                (e.event_type='field_changed' AND e.field IN ('area','rooms','floor','address','category')))
                AND k.rooms IS NOT NULL AND k.floor IS NOT NULL AND k.area IS NOT NULL
                ORDER BY k.ad_id,e.scan_id""",(s.isoformat(),e.isoformat())).fetchall()
            if not rows:continue
            # Never give credit for cache reuse between scheduler processes.
            d.reset_read_cache();windows+=1;largest=max(largest,len(rows))
            for _,_,rooms,floor,area in rows:
                p=[rooms,floor,area-0.11,area+0.11]
                x=ref.query(sql,p);y=d.query(sql,p)
                assert equivalent(x,y)
                jobs+=1
        results={"matching_jobs":jobs,"nonempty_windows":windows,"largest_window":largest,
                 "legacy":snap([ref]),"optimized_overlay":snap([d.base,d.delta]),"indexed_lookups":d.metrics["bir_indexed_lookups"],"production_writes":0,"billed_d1_usage":False}
        assert jobs>0 and d.metrics["bir_indexed_lookups"]==jobs
        assert results["optimized_overlay"]["read_proxy"]<187877
        assert results["optimized_overlay"]["bytes_returned"]<211646409
        # Verify invalidation using a true changed row and the same SQL.
        row=b.execute("SELECT id,house,detail_json FROM bir_objects WHERE present=1 AND json_extract(detail_json,'$.comnat') IS NOT NULL AND json_extract(detail_json,'$.etaj') IS NOT NULL AND json_extract(detail_json,'$.obschPloschad') IS NOT NULL LIMIT 1").fetchone()
        aid,house,raw=row
        detail=json.loads(raw);p=[detail["comnat"],detail["etaj"],float(detail["obschPloschad"])-0.11,float(detail["obschPloschad"])+0.11]
        assert aid in {x["id"] for x in d.query(sql,p)}
        # A second instance writes the delta; the first cache must invalidate.
        other=Overlay(d.base,d.delta,meta,"bir")
        other.execute("UPDATE bir_objects SET present=0 WHERE id=?",[aid])
        assert aid not in {x["id"] for x in d.query(sql,p)}
        other.execute("UPDATE bir_objects SET present=1 WHERE id=?",[aid])
        assert aid in {x["id"] for x in d.query(sql,p)}
        results["revision_invalidation_verified"]=True
        print("STAGE29_MATCH_CACHE "+json.dumps(results,sort_keys=True),flush=True)
        close_local(base,dbs)
if __name__=="__main__":main()
