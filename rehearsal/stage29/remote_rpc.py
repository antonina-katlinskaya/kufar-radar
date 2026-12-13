"""JSON-lines bridge for the actual Node collectors. Explicit config required.

Never emit data, credentials or URLs into diagnostic logs. A failed operation
prevents a successful release, unless the caller has recovered and completed
the whole job. A lost transport acknowledgement retains the gate owner.
"""
import json,sys,os
from .runtime_entry import remote_runtime,new_run_id
from .tick_ledger import claim,release_tick,validate_slot
ROLES={"bir","ads","bridge","shared"}
def serve(runtime,source,sink,kind):
    slot=os.getenv("STAGE29_SCHEDULED_SLOT") or None
    if slot is not None:validate_slot(kind,slot)
    runtime.acquire(new_run_id(kind))
    tick=claim(runtime,kind,slot) if slot else None
    duplicate=bool(slot and tick is None)
    if duplicate:runtime.release()
    finished=duplicate
    for line in source:
        try:
            req=json.loads(line);op=req["op"]
            if op=="admission":result={"admitted":not duplicate,"duplicate_tick":duplicate}
            elif op=="metrics":result=runtime.metrics()
            elif op in ("finish","abort"):
                if finished:raise ValueError("Already finished")
                if tick is not None:release_tick(runtime,tick,op=="finish")
                else:runtime.release()
                finished=True;result={"released":True,"success":op=="finish"}
            elif finished:raise ValueError("Runtime already finished")
            else:
                role=req.get("role")
                if role not in ROLES:raise ValueError("Unknown role")
                db=runtime.role(role)
                if op=="query":result=db.query(req["sql"],req.get("params"))
                elif op=="batch":result=db.batch(req["stmts"])
                else:raise ValueError("Unknown RPC operation")
            out={"ok":True,"result":result}
        except Exception as e:
            out={"ok":False,"error":type(e).__name__+": "+str(e)[:250]}
        print(json.dumps(out,ensure_ascii=False),file=sink,flush=True)
    return finished
def main():
    if len(sys.argv)!=3 or sys.argv[2] not in ("bir","bridge","nightly"):raise SystemExit("Specify configuration and collector kind")
    rt=remote_runtime(sys.argv[1])
    if sys.argv[2]=="nightly":rt.clients["bir"].write_ceiling=25000
    if not serve(rt,sys.stdin,sys.stdout,sys.argv[2]):
        raise SystemExit("Collector exited without confirming successful finish; owner retained")
if __name__=="__main__":main()
