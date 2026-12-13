"""Local and remote-injected entry points for the sparse overlay adapter.
The test RPC process accepts only local SQLite paths, never credentials.
"""
import contextlib, json, os, sys
from pathlib import Path
import pysqlite3 as sqlite
from .overlay_runtime import LocalDB, Overlay, metadata, initialize, ROLES
from .cutover_rehearsal import dbopen

def open_local(root,baseline,create=False):
    base=dbopen(baseline,True)
    meta=metadata(base);out={}
    for role in ROLES:
        p=Path(root)/(role+".sqlite")
        if create and p.exists():raise FileExistsError(p)
        d=dbopen(p)
        if create:initialize(LocalDB(d),meta,role)
        out[role]=Overlay(LocalDB(base),LocalDB(d),meta,role)
    return base,out

def close_local(base,dbs):
    for d in dbs.values():d.delta.c.close()
    base.close()
def report(dbs):
    return {r:{"base_rows_returned":d.base.reads,"delta_rows_returned":d.delta.reads,"base_queries":d.base.queries,"delta_queries":d.delta.queries,"local_delta_row_changes":d.delta.writes,**d.metrics} for r,d in dbs.items()}
def main():
    if os.getenv("CF_D1_API_TOKEN") or os.getenv("CF_ACCOUNT_ID"):raise RuntimeError("Local RPC cannot receive cloud credentials")
    root,baseline=sys.argv[1:3]
    b,dbs=open_local(root,baseline)
    try:
        for line in sys.stdin:
            try:
                req=json.loads(line);role=req.get("role");op=req["op"]
                if op=="metrics":result=report(dbs)
                elif op=="query":
                    if req["sql"]=="PRAGMA integrity_check":result=dbs[role].delta.query(req["sql"])
                    elif req["sql"]=="SELECT seq FROM sqlite_sequence WHERE name=?":result=dbs[role].delta.query(req["sql"],req["params"])
                    else:result=dbs[role].query(req["sql"],req.get("params"))
                elif op=="batch":result=dbs[role].batch(req["stmts"])
                else:raise ValueError("Invalid RPC operation")
                print(json.dumps({"ok":True,"result":result},ensure_ascii=False),flush=True)
            except Exception as e:
                # The local test can report error type and SQL shape, not rows.
                print(json.dumps({"ok":False,"error":type(e).__name__+": "+str(e)[:250]},ensure_ascii=False),flush=True)
    finally:close_local(b,dbs)
if __name__=="__main__":main()
