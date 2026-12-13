"""Reconcile a small trial on actual historic schema, not production."""
def main():
    import contextlib,json,sys,tempfile,uuid
    import pysqlite3 as sqlite3
    from rehearsal.stage28.cutover_rehearsal import dbopen
    from rehearsal.stage28.overlay_runtime import LocalDB,ROLES,APPEND,ident,tomb,values_sql
    from rehearsal.stage29.prepare_inactive_roles import prepare
    from rehearsal.stage29.runtime_entry import ORIGINAL,Runtime,schema_metadata
    from rehearsal.stage29.baseline_freeze import install,freeze,verify
    from rehearsal.stage29.finalize_inactive_roles import finalize
    from rehearsal.stage29.trial_rollback import plan,reconcile,unseal_local
    from rehearsal.stage27.verify import database_fingerprint
    from rehearsal.stage28.overlay_proof import ordered,compare_rows,key_for
    from rehearsal.stage28.cutover_rehearsal import sequence_map
    class AtomicLocalDB(LocalDB):
        def batch(self,stmts):
            self.c.execute('BEGIN IMMEDIATE')
            try:return super().batch(stmts)
            except BaseException:
                self.c.rollback();raise
    def reject(fn):
        try:fn()
        except (RuntimeError,sqlite3.DatabaseError):return
        raise AssertionError("Unsafe operation accepted")
    with contextlib.ExitStack() as stack:
        original=stack.enter_context(contextlib.closing(dbopen(sys.argv[1],True)))
        clients={r:AtomicLocalDB(stack.enter_context(contextlib.closing(sqlite3.connect(":memory:")))) for r in ("baseline",*ROLES)}
        base=clients["baseline"];original.backup(base.c)
        meta,_=schema_metadata(base)
        prepare(clients)
        install(base,ORIGINAL);freeze(base,ORIGINAL,"rollback-trial-fixture","2026-12-12T12:00:00Z")
        bindings={r:{"id":str(uuid.uuid4()),"name":"bir-overlay-fixture-"+r} for r in clients}
        cfg=finalize(clients,bindings,"rollback-trial-fixture",apply=True)["config"]
        rt=Runtime(cfg,clients)
        rt.gate.switch(0,"overlay",roles_verified=True,backup_verified=True,quota_verified=True,all_writers_routed=True)
        rt.acquire("bridge:trial-fixture")
        ad=base.query("SELECT ad_id,price_eur FROM kufar_ads_live WHERE present=1 AND price_eur>0 LIMIT 1")[0]
        price=ad["price_eur"]+123
        rt.role("ads").execute("UPDATE kufar_ads_live SET price_eur=? WHERE ad_id=?",[price,ad["ad_id"]])
        rt.role("ads").execute("INSERT INTO kufar_bridge_events(ad_id,observed_at,event_type,field,old_value,new_value,scan_id) VALUES(?,?,?,?,?,?,?)",[ad["ad_id"],"2026-12-13T00:00:00Z","field_changed","price_eur",str(ad["price_eur"]),str(price),"trial-fixture"])
        rt.release()
        reject(lambda:plan(clients,cfg,meta))
        rt.gate.close(1)
        reject(lambda:plan(clients,cfg,meta,max_rows=1))
        reject(lambda:plan(clients,cfg,meta,max_bytes=1))
        planned=plan(clients,cfg,meta)
        assert sum(len(p["rows"]) for p in planned.values())>=2
        reject(lambda:unseal_local(clients,cfg,meta,planned))
        reject(lambda:reconcile(clients,cfg,meta,planned,stop_after=1))
        assert verify(base,ORIGINAL)
        reject(lambda:base.execute("UPDATE kufar_ads_live SET price_eur=0 WHERE ad_id=?",[ad["ad_id"]]))
        report=reconcile(clients,cfg,meta,planned)
        assert reconcile(clients,cfg,meta,planned)["mutations"]==0
        assert unseal_local(clients,cfg,meta,planned)["source_unsealed"]
        assert base.query("SELECT price_eur FROM kufar_ads_live WHERE ad_id=?",[ad["ad_id"]])==[{"price_eur":price}]
        assert len(base.query("SELECT scan_id FROM kufar_bridge_events WHERE scan_id='trial-fixture'"))==1
        assert base.c.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        assert rt.gate.state()==({"mode":"overlay","epoch":1,"closed":1},[])
        print("STAGE29_TRIAL_ROLLBACK "+json.dumps({**report,"interruption_recovered":True,"repeat_mutations":0,"new_history_preserved":True,"original_tables":17,"gate_still_closed":True,"production_writes":0,"remote_rollback_verified":False}),flush=True)
        # Also replay the actual 4,712 changes between two retained
        # snapshots, not just the two synthetic mutations above. Fresh
        # isolated baseline and empty deltas; production is inaccessible.
        other=stack.enter_context(contextlib.closing(dbopen(sys.argv[2],True)))
        actual={r:AtomicLocalDB(stack.enter_context(contextlib.closing(sqlite3.connect(":memory:")))) for r in ("baseline",*ROLES)}
        target=actual["baseline"];original.backup(target.c)
        before_pages=target.c.execute("PRAGMA page_count").fetchone()[0]
        page_size=target.c.execute("PRAGMA page_size").fetchone()[0]
        prepare(actual);install(target,ORIGINAL);freeze(target,ORIGINAL,"rollback-actual-fixture","2026-12-12T12:00:00Z")
        cfg2=finalize(actual,bindings,"rollback-actual-fixture",apply=True)["config"]
        live=Runtime(cfg2,actual)
        live.gate.switch(0,"overlay",roles_verified=True,backup_verified=True,quota_verified=True,all_writers_routed=True)
        live.gate.close(1)
        total=0
        for name in sorted(ORIGINAL):
            m=meta[name];d=actual[m["role"]];pk=m["pk"];cols=m["cols"]
            idx=[cols.index(k) for k in pk]
            triggers=d.query("SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND tbl_name=?",[name])
            stmts=[("DROP TRIGGER "+ident(r["name"]),[]) for r in triggers]
            for change,row in compare_rows(ordered(original,name,pk),ordered(other,name,pk),idx):
                if change=="delete":
                    assert name not in APPEND
                    stmts.append((values_sql(tomb(name),pk),list(key_for(row,idx))))
                else:stmts.append((values_sql(name,cols),list(row)))
                total+=1
            if m["seq"] is not None:stmts.append(("UPDATE sqlite_sequence SET seq=? WHERE name=?",[sequence_map(other)[name],name]))
            stmts.extend((r["sql"],[]) for r in triggers)
            if stmts:d.batch(stmts)
        assert total==4712
        before_queries=target.queries
        plan2=plan(actual,cfg2,meta)
        size=sum(len(json.dumps(p,ensure_ascii=False).encode()) for p in plan2.values())
        report2=reconcile(actual,cfg2,meta,plan2)
        assert unseal_local(actual,cfg2,meta,plan2)["source_unsealed"]
        assert database_fingerprint(target.c)==database_fingerprint(other)
        rollback_queries=target.queries-before_queries
        growth=(target.c.execute("PRAGMA page_count").fetchone()[0]-before_pages)*page_size
        print("STAGE29_TRIAL_ACTUAL_DIFF "+json.dumps({"historical_delta_rows":total,"serialized_delta_bytes":size,"local_file_growth_bytes":growth,"baseline_queries":rollback_queries,"full_original_fingerprint_matched":True,"batches":report2["batches"],"mutations":report2["mutations"],"production_writes":0}),flush=True)
if __name__=="__main__":main()
