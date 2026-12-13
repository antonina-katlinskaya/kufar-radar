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
    "parking":{"parked","aborting"}, "aborting":{"restored"},
    "parked":{"sealing","aborting"}, "sealing":{"sealed"},
    "sealed":{"backed_up"}, "backed_up":{"opening","closing"},
    "opening":{"trial","closing"}, "trial":{"closing","confirmed"},
    "closing":{"closed"}, "closed":{"retiring"}, "retiring":{"retired"},
    "retired":{"replaying"}, "replaying":{"verified"}, "verified":{"restoring"},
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

    def start(self):
        require(self.gate.state()==({"mode":"legacy","epoch":0,"closed":1},[]),"Unprepared shared gate")
        require(not schema(self.db),"Another trial session exists")
        snapshot=writers.states()
        for name in writers.WORKERS:
            require(writers.schedules(name)==writers.OLD.get(name,[]) and
                    writers.public(name)==(name in writers.OLD),"Unexpected starting route")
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

    def verify(self,cfg,anchor,phase):
        r=self.read()
        return bool(anchor and cfg["cut_id"]==self.cut and r["phase"]==phase and r["anchor"]==anchor)

    def close_trial(self,cfg,anchor,active):
        require(cfg["cut_id"]==self.cut,"Wrong trial")
        phase=self.read()["phase"]
        require(self.verify(cfg,anchor,phase),"Wrong anchor")
        if phase!="closing":self.move(phase,"closing")
        state,_=self.gate.state()
        require(state["epoch"]==cfg["epoch"] and state["mode"]=="overlay","Wrong active epoch")
        if not state["closed"]:self.gate.close(cfg["epoch"])
        require(self.gate.state()[0]==dict(epoch=cfg["epoch"],mode="overlay",closed=1),"Gate remains open")
        if not writers.park(active,lambda:self.verify(cfg,anchor,"closing")):return False
        self.move("closing","closed")
        return True
