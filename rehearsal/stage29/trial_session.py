"""Persistent ownership of a single trial. No clock-based lease stealing."""
import json
import re
from . import writer_control as writers
from .d1_cutover_gate import RemoteGate

TABLE="stage29_session"
DDL=("CREATE TABLE stage29_session(id INTEGER PRIMARY KEY CHECK(id=1),"
     "cut_id TEXT NOT NULL,owner TEXT NOT NULL,phase TEXT NOT NULL,"
     "snapshot TEXT NOT NULL,anchor TEXT NOT NULL,plan TEXT NOT NULL)")
TRANSITIONS={
    "unsealing":{"aborting"}, "parking":{"parked","aborting"}, "aborting":{"restored"},
    "parked":{"sealing","aborting"}, "sealing":{"sealed","aborting"},
    "sealed":{"backed_up"}, "backed_up":{"opening","closing"},
    "opening":{"trial","closing"}, "trial":{"closing","confirmed"},
    "closing":{"closed"}, "closed":{"retiring"}, "retiring":{"retired"},
    "retired":{"replaying"}, "replaying":{"verified"}, "verified":{"releasing"}, "releasing":{"restoring"},
    "restoring":{"restored"}
}


def require(ok,why):
    if not ok:raise RuntimeError(why)


def schema(db):
    return db.query("SELECT sql FROM sqlite_schema WHERE name=?",[TABLE])


class Session:
    def __init__(self,shared,cut,owner):
        require(re.fullmatch(r"trial-[1-9][0-9]{4,6}-[A-Za-z0-9._-]{1,90}",cut),"Invalid cut")
        require(re.fullmatch(r"[0-9]+-[0-9]+",owner),"Missing exact Actions run and attempt")
        self.db,self.cut,self.owner=shared,cut,owner
        self.gate=RemoteGate(shared)

    def read(self):
        rows=self.db.query("SELECT cut_id,owner,phase,snapshot,anchor,plan FROM stage29_session WHERE id=1")
        require(len(rows)==1 and rows[0]["cut_id"]==self.cut and rows[0]["owner"]==self.owner,
                "Unexpected coordinator. Never auto-expire a prior run")
        return rows[0]

    def holds(self,phase):
        return self.read()["phase"]==phase

    def start(self,*,before_create=None):
        require(self.gate.state()==({"mode":"legacy","epoch":0,"closed":1},[]),"Unprepared shared gate")
        require(not schema(self.db),"Another trial session exists")
        from rehearsal.stage28.d1_overlay_transport import D1Rest
        if isinstance(self.db,D1Rest):
            from .trial_capacity import before_parking
            before_parking(self.cut)
        snapshot=writers.states()
        for name in writers.WORKERS:
            require(writers.schedules(name)==writers.OLD.get(name,[]) and
                    writers.public(name)==(name in writers.OLD),"Unexpected starting route")
        if before_create is not None:
            before_create(snapshot)
            require(self.gate.state()==({"mode":"legacy","epoch":0,"closed":1},[]) and
                    not schema(self.db),"Cutover state changed during wait")
        self.db.batch([(DDL,[]),("INSERT INTO stage29_session VALUES(1,?,?,'parking',?,'','')",
                                 [self.cut,self.owner,json.dumps(snapshot,sort_keys=True)])])
        require(self.holds("parking") and self.snapshot()==snapshot,"Session creation not confirmed")

    def snapshot(self):
        return json.loads(self.read()["snapshot"])

    def move(self,old,new,digest=None):
        require(new in TRANSITIONS.get(old,set()),"Invalid transition")
        row=self.read()
        require(row["phase"]==old,"Stale coordinator phase")
        if new in ("backed_up","replaying"):
            require(isinstance(digest,str) and re.fullmatch("[a-f0-9]{64}",digest),"Unpinned receipt")
            row["anchor" if new=="backed_up" else "plan"]=digest
        else:require(digest is None,"Unexpected digest")
        self.db.execute("UPDATE stage29_session SET phase=?,anchor=?,plan=? WHERE id=1 AND cut_id=? AND owner=? AND phase=?",
                        [new,row["anchor"],row["plan"],self.cut,self.owner,old])
        row["phase"]=new
        require(self.read()==row,"Unconfirmed coordinator state")

    def park_legacy(self):
        require(self.holds("parking"),"Incorrect stop phase")
        if not writers.park(self.snapshot(),lambda:self.holds("parking")):return False
        self.move("parking","parked")
        return True

    def abort_unsealed(self,baseline):
        def safe(mode):
            return (mode=="legacy" and self.holds("aborting") and
                    self.gate.state()==({"mode":"legacy","epoch":0,"closed":1},[]) and
                    not baseline.query("SELECT name FROM sqlite_schema WHERE name GLOB 'stage29_*'"))
        old=self.read()["phase"]
        if old!="aborting":self.move(old,"aborting")
        require(safe("legacy"),"Cannot restore legacy writers after seal")
        writers.resume(self.snapshot(),"legacy",safe)
        self.move("aborting","restored")

    def admit_once(self,epoch):
        # Cancellation and opening serialize in the same shared D1 database.
        self.db.execute("UPDATE cutover_control SET mode='overlay',epoch=?,closed=0,expected=? "
                        "WHERE id=1 AND closed=1 AND mode='legacy' AND epoch=? AND EXISTS "
                        "(SELECT 1 FROM stage29_session WHERE id=1 AND owner=? AND cut_id=? AND phase='opening')",
                        [epoch,epoch-1,epoch-1,self.owner,self.cut])
        require(self.holds("opening") and self.gate.state()[0]==dict(mode="overlay",epoch=epoch,closed=0),
                "Admission superseded or rejected")

    def abort_before_admission(self,base,legacy_ready):
        from .baseline_freeze import verify,guard_definitions,qi,SEAL
        from .runtime_entry import ORIGINAL
        phase=self.read()["phase"]
        require(phase in ("sealing","sealed","backed_up","opening","unsealing","aborting"),
                "Use reconciliation for a live or previously admitted trial")
        expected=({"mode":"legacy","epoch":0,"closed":1},[])
        require(self.gate.state()==expected and not getattr(base,"uncertain_write",False)
                and not getattr(self.db,"uncertain_write",False),"Reconcile uncertain D1 responses first")
        require(legacy_ready(self.snapshot()) is True,"Original route not verified")
        if phase=="aborting":
            return self.abort_unsealed(base)
        require(writers.parked(),"Writers no longer parked")
        if phase!="unsealing":
            rows=verify(base,ORIGINAL)
            require(len(rows)==1 and rows[0]["cut_id"]==self.cut,"Not this session's sealed baseline")
            self.db.execute("UPDATE stage29_session SET phase='unsealing' WHERE id=1 AND cut_id=? AND owner=? "
                            "AND phase=? AND EXISTS (SELECT 1 FROM cutover_control WHERE id=1 "
                            "AND mode='legacy' AND epoch=0 AND closed=1) AND NOT EXISTS (SELECT 1 FROM cutover_owners)",
                            [self.cut,self.owner,phase])
        require(self.holds("unsealing") and self.gate.state()==expected,"Admission already occurred")
        remaining=base.query("SELECT name FROM sqlite_schema WHERE name GLOB 'stage29_*'")
        if remaining:
            rows=verify(base,ORIGINAL)
            defs=guard_definitions(ORIGINAL)
            require(len(rows)==1 and rows[0]["cut_id"]==self.cut and
                    {r["name"] for r in remaining}==set(defs)|{SEAL},"Unexpected seal inventory")
            require(self.holds("unsealing") and writers.parked() and legacy_ready(self.snapshot()) is True,
                    "Lost exclusion before release")
            base.batch([("DROP TRIGGER "+qi(n),[]) for n in sorted(defs)]+[("DROP TABLE "+SEAL,[])])
        require(not base.query("SELECT name FROM sqlite_schema WHERE name GLOB 'stage29_*'"),"Seal remains")
        self.move("unsealing","aborting")
        self.abort_unsealed(base)

    def verify(self,cfg,anchor,phase):
        r=self.read()
        return bool(anchor and cfg["cut_id"]==self.cut and r["phase"]==phase and r["anchor"]==anchor)

    def _settle_remote(self,cfg,anchor,active):
        from .prepare_inactive_roles import BINDINGS
        require(cfg["bindings"]==BINDINGS and self.db.url.endswith("/database/"+BINDINGS["shared"]["id"])
                and not self.db.uncertain_write,"Unverified shared client")
        lease=lambda:self.verify(cfg,anchor,"closing")
        if not writers.park(active,lease):return False
        # Only settle after every delta has been physically fenced, even
        # when the last owner exited after the coordinator closed admission.
        return lease() and writers.parked()

    def close_trial(self,cfg,anchor,active):
        require(cfg["cut_id"]==self.cut,"Wrong trial")
        phase=self.read()["phase"]
        require(self.verify(cfg,anchor,phase),"Wrong anchor")
        if phase!="closing":self.move(phase,"closing")
        state,_=self.gate.state()
        require(state["epoch"]==cfg["epoch"] and state["mode"]=="overlay","Wrong active epoch")
        from rehearsal.stage28.d1_overlay_transport import D1Rest
        remote=isinstance(self.db,D1Rest)
        if remote and not self._settle_remote(cfg,anchor,active):return False
        if not state["closed"]:self.gate.close(cfg["epoch"])
        require(self.gate.state()[0]==dict(epoch=cfg["epoch"],mode="overlay",closed=1),"Gate remains open")
        # Interrupted owners are retired only after physical fencing and evidence readback.
        if not remote and not writers.park(active,lambda:self.verify(cfg,anchor,"closing")):return False
        self.move("closing","closed")
        return True

    def cancel_staging(self,clients,cfg,anchor,digest,legacy_ready):
        from .worker_release import stage_trial
        from .anchor_control import set_route
        require(self.gate.state()==(dict(mode="legacy",epoch=0,closed=1),[]),"Already admitted")
        set_route(self,cfg,digest,False)
        require(stage_trial(self,clients,cfg,anchor,digest,False),"Native cancellation incomplete")
        self.abort_before_admission(clients["baseline"],legacy_ready)

    def stage_routes(self,clients,cfg,anchor,digest,enable):
        from .worker_release import stage_trial
        from .anchor_control import set_route
        require(self.verify(cfg,digest,"backed_up" if enable else "retired"),"Invalid deployment receipt")
        require(stage_trial(self,clients,cfg,anchor,digest,enable),"Native staging incomplete")
        if enable:set_route(self,cfg,digest,True)

    def open_trial(self,clients,cfg,anchor,digest,usage,overlay_states,route_ready):
        from .sparse_checkpoint import load_anchor_manifest
        from .trial_capacity import check
        from .trial_meter import for_cut
        from .trial_bundle import validate_trial
        from .runtime_entry import Runtime,schema_metadata
        require(self.verify(cfg,digest,"backed_up"),"No verified anchor for this run")
        require(clients["shared"] is self.db and writers.parked(),"Missing external exclusion")
        manifest,_=load_anchor_manifest(anchor,digest)
        require(manifest["config"]==cfg and manifest.get("initial_sequences"),"Anchor binding differs")
        rt=Runtime(cfg,clients)
        meta,_=schema_metadata(rt.base)
        plans=for_cut(meta,cfg)
        validate_trial(clients,cfg,meta,plans)
        require(self.gate.state()==({"mode":"legacy","epoch":cfg["epoch"]-1,"closed":1},[]),"Gate changed")
        from rehearsal.stage28.d1_overlay_transport import D1Rest
        if isinstance(self.db,D1Rest):self.stage_routes(clients,cfg,anchor,digest,True)
        require(route_ready("overlay",cfg,overlay_states) is True,"Routing not verified")
        from .grouped_return import admission
        admission(rt.base._req("",None)["file_size"],usage,cfg)
        if not overlay_states or set(overlay_states)!=set(writers.JOBS):
            raise RuntimeError("Missing explicit target state")
        self.move("backed_up","opening")
        self.admit_once(cfg["epoch"])
        def ready(mode):
            return (mode=="overlay" and self.verify(cfg,digest,"opening") and
                    self.gate.state()[0]==dict(mode=mode,epoch=cfg["epoch"],closed=0) and
                    route_ready(mode,cfg,overlay_states) is True)
        require(ready("overlay"),"Trial gate not confirmed")
        writers.resume(self.snapshot(),"overlay",ready,overlay_states=overlay_states)
        self.move("opening","trial")

    def replay(self,account,token,analytics,anchor,save_evidence):
        from .retire_trial import retire_from_anchor
        from .sealed_recovery import recover_from_anchor
        args=(account,token,analytics,anchor,self.read()["anchor"])
        def exclusive(c,d):
            return self.verify(c,d,"retiring")
        if self.holds("closed"):self.move("closed","retiring")
        if self.holds("retiring"):
            retire_from_anchor(*args,exclusive,save_evidence)
            self.move("retiring","retired")
        if self.holds("retired"):
            from rehearsal.stage28.d1_overlay_transport import D1Rest
            if isinstance(self.db,D1Rest):
                from .sparse_checkpoint import load_anchor_manifest
                from .prepare_inactive_roles import BINDINGS
                cfg=load_anchor_manifest(anchor,args[-1])[0]["config"]
                clients={r:D1Rest(account,token,b["id"],readonly=True,expected_name=b["name"],
                                  allowed_ids={b["id"]}) for r,b in BINDINGS.items() if r!="shared"}
                self.stage_routes(dict(clients,shared=self.db),cfg,anchor,args[-1],False)
            preview=recover_from_anchor(*args,lambda c,d:self.verify(c,d,"retired"))
            self.move("retired","replaying",preview["plan_digest"])
        require(self.holds("replaying"),"No replay authorized")
        plan=self.read()["plan"]
        result=recover_from_anchor(*args,lambda c,d:self.verify(c,d,"replaying"),expected_plan=plan)
        require(result["applied"] and result["source_still_sealed"] and result["plan_digest"]==plan,
                "Missing reconciliation receipt")
        self.move("replaying","verified")
        return result

    def restore(self,clients,cfg,anchor,usage,legacy_ready):
        from . import trial_rollback as rb, return_store
        from .trial_capacity import check,MAX_TRIAL_BYTES,MAX_TRIAL_ROWS
        from .runtime_entry import digest,schema_metadata
        from .sparse_checkpoint import load_anchor_manifest
        from .prepare_inactive_roles import BINDINGS
        from .retire_trial import guards,installed,ROLES
        from rehearsal.stage28.d1_overlay_transport import D1Rest
        receipt=self.read()
        require(receipt["phase"] in ("verified","releasing","restoring"),"Unverified replay")
        manifest,_=load_anchor_manifest(anchor,receipt["anchor"])
        require(cfg==manifest["config"] and cfg["bindings"]==BINDINGS and self.cut==cfg["cut_id"],
                "Restoration target changed")
        require(self.db is clients["shared"] and set(clients)==set(BINDINGS),"Unexpected clients")
        for role,b in BINDINGS.items():
            client=clients[role]
            require(isinstance(client,D1Rest) and client.url.endswith("/database/"+b["id"])
                    and not client.uncertain_write,"Wrong or uncertain D1 client")
        base=clients["baseline"]
        def access(db):
            require(any(db is c for c in clients.values()),"Unpinned database")
        def safe(mode):
            return (mode=="legacy" and self.verify(cfg,receipt["anchor"],"restoring") and
                    self.gate.state()==(dict(mode="overlay",epoch=cfg["epoch"],closed=1),[])
                    and legacy_ready(mode,cfg,self.snapshot()) is True)
        if receipt["phase"] in ("verified","releasing"):
            require(writers.parked(),"Missing external exclusion")
            if receipt["phase"]=="verified":
                from .anchor_control import set_route
                set_route(self,cfg,receipt["anchor"],False)
            for role in ROLES:
                require(installed(clients[role])==guards(clients[role],role),"Missing physical fence")
            if receipt["phase"]=="verified":
                self.move("verified","releasing")
            def before(_):
                check(base._req("",None)["file_size"],usage,0,0)
                require(self.verify(cfg,receipt["anchor"],"releasing") and writers.parked() and
                        legacy_ready("legacy",cfg,self.snapshot()) is True,"Legacy route unavailable")
            before(None)
            meta,_=schema_metadata(base)
            if base.query("SELECT name FROM sqlite_schema WHERE name GLOB 'stage29_*'"):
                data=rb.plan(clients,cfg,meta,access=access,max_rows=MAX_TRIAL_ROWS,max_bytes=MAX_TRIAL_BYTES)
                require(digest({"config":cfg,"delta":data})==receipt["plan"],"Plan changed before release")
                data=return_store.verify_before_release(cfg,data,lambda:before(None))
                rb.unseal_local(clients,cfg,meta,data,access=access,before_batch=before)
            else:
                # D1 committed the unseal before the coordinator could advance.
                from .runtime_entry import SCHEMA_SQL,ORIGINAL
                schema=[r for r in base.query(SCHEMA_SQL) if r["tbl_name"] in ORIGINAL]
                require(digest({"schema":schema,"sequences":manifest["initial_sequences"]})==
                        cfg["schema_digest"],"Released schema changed")
                rb.closed(clients,cfg)
                from .grouped_return import active
                data=(rb.grouped_plan(clients,meta,MAX_TRIAL_ROWS,MAX_TRIAL_BYTES,cfg=cfg) if active(cfg)
                      else rb._delta_plan(clients,meta,MAX_TRIAL_ROWS,MAX_TRIAL_BYTES))
                require(digest({"config":cfg,"delta":data})==receipt["plan"],"Released plan changed")
                data=return_store.verify_before_release(cfg,data,lambda:before(None))
                rb._verify_rows(clients,meta,data)
                before(None)
            self.move("releasing","restoring")
        require(safe("legacy") and not base.query("SELECT name FROM sqlite_schema WHERE name GLOB 'stage29_*'"),
                "Legacy route cannot reopen")
        writers.resume(self.snapshot(),"legacy",safe)
        self.move("restoring","restored")
