"""Install exact original SQL guards on explicitly identified delta roles.
No default credentials, no direct production entrypoint. A closed, idle gate
is mandatory. A partial failure leaves admission closed; retry verifies all
already installed definitions before continuing.
"""
from rehearsal.stage29.runtime_entry import validate_config,schema_metadata,ORIGINAL
from rehearsal.stage29.baseline_freeze import verify
from rehearsal.stage29.d1_cutover_gate import RemoteGate
from rehearsal.stage28.overlay_runtime import ROLES,chunks
def install(clients,cfg,*,apply=False):
    cfg=validate_config(cfg)
    if set(clients)!={"baseline",*ROLES}:raise ValueError("Wrong physical role set")
    gate=RemoteGate(clients["shared"])
    state,owners=gate.state()
    allowed=({"mode":"legacy","epoch":cfg["epoch"]-1,"closed":1},{"mode":"overlay","epoch":cfg["epoch"],"closed":1})
    if state not in allowed or owners:raise RuntimeError("Native guard installation requires closed, idle gate")
    base=clients["baseline"]
    seal=verify(base,ORIGINAL)
    if len(seal)!=1 or seal[0]["cut_id"]!=cfg["cut_id"]:raise RuntimeError("Wrong baseline seal")
    meta,digest=schema_metadata(base)
    if digest!=cfg["schema_digest"]:raise RuntimeError("Wrong sealed schema")
    plans={}
    for role in ROLES:
        d=clients[role]
        identity=d.query("SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1")
        if identity!=[{"role":role,"cut_id":cfg["cut_id"],"schema_digest":digest}]:raise RuntimeError("Wrong delta identity")
        tables=[t for t,m in meta.items() if m["role"]==role]
        expected={sql for t in tables for sql in meta[t]["triggers"]}
        query="SELECT sql FROM sqlite_schema WHERE type='trigger' AND tbl_name IN ("+",".join("?" for _ in tables)+")"
        actual={x["sql"] for x in d.query(query,tables)} if tables else set()
        if actual-expected:raise RuntimeError("Unexpected or changed original SQL guard: "+role)
        plans[role]=(query,tables,expected,sorted(expected-actual))
    if apply:
        for role,(query,tables,expected,missing) in plans.items():
            if gate.state()!=(state,[]):raise RuntimeError("Gate changed; refuse further installation")
            d=clients[role]
            for part in chunks(missing,30):d.batch([(sql,[]) for sql in part])
            actual={r["sql"] for r in d.query(query,tables)} if tables else set()
            if actual!=expected:raise RuntimeError("Guard readback differs: "+role)
        if gate.state()!=(state,[]):raise RuntimeError("Gate changed during installation")
    return {"guard_counts":{r:len(p[2]) for r,p in plans.items()},"missing":{r:len(p[3]) for r,p in plans.items()},"applied":apply,"gate_closed":True}
