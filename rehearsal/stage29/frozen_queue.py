"""Finish already accepted versions inside the terminal D1 fences."""
import json,subprocess
from pathlib import Path
from .retire_trial import installed,require,guards
from .runtime_entry import Runtime
from .trial_meter import MATCH_ROWS

class FrozenDelta:
    def __init__(self,db,role,lease):
        self.db,self.role,self.lease=db,role,lease
        self.expected=guards(db,role)
        self.query=db.query

    def batch(self,stmts):
        # D1 batch is one transaction. No other writer can see a removed guard.
        allowed={"ads":["pending_proposals"],"bridge":["kufar_match_proposals",
                 "overlay_deleted_kufar_match_proposals","proposal_applied_versions"]}
        names=[name for name in self.expected if any(name=="stage29_retired_"+op+"_"+table
               for op in ("insert","update","delete") for table in allowed[self.role]+["stage29_window","overlay_revision"])]
        require(self.lease() and installed(self.db)==self.expected and names,"Missing recovery fence")
        ops=[('DROP TRIGGER "' + name + '"',[]) for name in names]+stmts+[(self.expected[n],[]) for n in names]
        require(len(ops)<=100,"Oversized settlement")
        self.db.batch(ops)
        require(installed(self.db)==self.expected,"Terminal fence changed")

def settle(clients,cfg,lease):
    ads=clients["ads"]
    queue=ads.query("SELECT ad_id,version,payload FROM pending_proposals ORDER BY version,ad_id LIMIT 86")
    if not queue:return
    require(len(queue)<=MATCH_ROWS and lease(),"Invalid frozen queue")
    rt=Runtime(cfg,clients)
    for role in ("ads","bridge"):
        rt.dbs[role].delta=FrozenDelta(clients[role],role,lease)
    def compute(matches):
        raw=subprocess.run(["node",str(Path(__file__).with_suffix(".mjs"))],input=json.dumps(
            dict(queue=queue,matches=matches)),text=True,capture_output=True,timeout=45,check=True).stdout
        result=json.loads(raw)
        require(len(result)==len(queue),"Incomplete projection")
        return result
    matches=[rt.dbs["bir"].query(*q) if q else [] for q in compute(None)]
    for item,ops in zip(queue,compute(matches)):
        key,version=item["ad_id"],item["version"]
        require(len(ops)==2 and ops[-1][1]==[key,version],"Unexpected proposal")
        rt.dbs["bridge"].batch(ops)
        current=clients["bridge"].query("SELECT version FROM proposal_applied_versions WHERE ad_id=?",[key])
        require(len(current)==1 and current[0]["version"]>=version,"Unconfirmed proposal")
        rt.dbs["ads"].batch([("DELETE FROM pending_proposals WHERE ad_id=? AND version=?",[key,version])])
    require(not ads.query("SELECT ad_id FROM pending_proposals LIMIT 1"),"Settlement incomplete")
