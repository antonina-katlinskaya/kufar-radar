"""Production pre-seal validation, strictly read-only. Cannot activate.
Validate all destination schema, empty role data, provisional sequences and
closed gate before any irreversible operation. Live source sequences may
advance; final sealed sequences must still be revalidated at finalization.
"""
import json, os
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage28.overlay_runtime import ROLES
from rehearsal.stage29.prepare_inactive_roles import BINDINGS, plan, verify
from rehearsal.stage29.runtime_entry import ORIGINAL, schema_metadata
from rehearsal.stage29.baseline_freeze import user_tables
from rehearsal.stage29.daily_checkpoint import account_usage, allowance

def check(clients):
    if set(clients)!={"baseline",*ROLES}: raise ValueError("Wrong physical roles")
    base=clients["baseline"]
    if user_tables(base)!=ORIGINAL: raise RuntimeError("Expected original unsealed baseline")
    meta,_=schema_metadata(base)
    roles={}
    for role in ROLES:
        _,expected=plan(meta,role)
        roles[role]=verify(clients[role],expected,role,meta)
    after,_=schema_metadata(base)
    def without_sequence(m):
        return {t:{k:v for k,v in x.items() if k!="seq"} for t,x in m.items()}
    if without_sequence(meta)!=without_sequence(after) or user_tables(base)!=ORIGINAL:
        raise RuntimeError("Baseline schema changed during preflight")
    return {"roles":roles,"schema_compatible":True,"source_unsealed":True,
            "gate_closed":True,"activated":False,"authorization_to_seal":False}

def main():
    if os.getenv("GITHUB_REPOSITORY")!="antonina-katlinskaya/kufar-radar" or os.getenv("STAGE29_PRESEAL_READONLY")!="1":
        raise RuntimeError("Explicit read-only preflight required")
    account=os.environ["CF_ACCOUNT_ID"]; token=os.environ["CF_D1_API_TOKEN"]
    usage=account_usage(account,os.environ["CF_D1_ANALYTICS_TOKEN"])
    budget=allowance(usage,10000)
    if budget<10000: raise RuntimeError("Insufficient reserve for preflight")
    allowed={v["id"] for v in BINDINGS.values()}
    clients={r:D1Rest(account,token,v["id"],readonly=True,expected_name=v["name"],allowed_ids=allowed) for r,v in BINDINGS.items()}
    result=check(clients)
    metrics={r:dict(c.metrics) for r,c in clients.items()}
    if any(m["rows_written"] for m in metrics.values()): raise RuntimeError("Unexpected write")
    result.update(usage=usage,metrics=metrics,production_writes=0)
    print("STAGE29_PRESEAL_READONLY "+json.dumps(result,sort_keys=True),flush=True)
if __name__=="__main__":main()
