"""Bind pre-created inactive roles to the final, already sealed cut.

This is NOT a cutover command. It accepts a sealed source and a closed idle
gate, performs no baseline mutation, and cannot open the gate. The production
orchestrator must separately verify writer shutdown, independent recovery,
actual quota and routing before sealing or activating any system.

A partial destination failure is recoverable: an exact completed role is
recognized; a conflicting identity, nonempty data or schema drift is refused.
"""
from rehearsal.stage28.overlay_runtime import ROLES,ident
from rehearsal.stage29.runtime_entry import schema_metadata,validate_config,ORIGINAL
from rehearsal.stage29.baseline_freeze import verify as verify_seal
from rehearsal.stage29.d1_cutover_gate import RemoteGate
from rehearsal.stage29.prepare_inactive_roles import plan,SCHEMA

def finalize(clients,bindings,cut_id,epoch=1,*,apply=False,session=None):
    if set(clients)!={"baseline",*ROLES}:raise ValueError("Wrong bindings")
    base=clients["baseline"]
    meta,fingerprint=schema_metadata(base)
    cfg=validate_config({"version":1,"cut_id":cut_id,"epoch":epoch,"schema_digest":fingerprint,"bindings":bindings})
    seal=verify_seal(base,ORIGINAL)
    if len(seal)!=1 or seal[0]["cut_id"]!=cut_id:raise RuntimeError("Finalization requires exact sealed cut")
    gate=RemoteGate(clients["shared"])
    state={"mode":"legacy","epoch":epoch-1,"closed":1}
    def idle():
        if gate.state()!=(state,[]):raise RuntimeError("Cutover gate not closed and idle")
    idle()
    plans={}
    for role in ROLES:
        d=clients[role]
        _,expected=plan(meta,role)
        actual_schema=d.query(SCHEMA)
        if role=="shared" and session is not None:
            from .trial_session import schema,DDL
            if session.db is not d or session.cut!=cut_id or not session.holds("sealing") or schema(d)!=[{"sql":DDL}]:
                raise RuntimeError("Invalid transition owner")
            actual_schema=[r for r in actual_schema if r["name"]!="stage29_session"]
        if actual_schema!=expected:raise RuntimeError("Staged role schema differs: "+role)
        tables={x["name"] for x in expected if x["type"]=="table"}
        for t in sorted(tables-{"overlay_revision","cutover_control","overlay_identity"}):
            if d.query("SELECT COUNT(*) AS n FROM "+ident(t))!=[{"n":0}]:raise RuntimeError("Staging role contains data: "+t)
        if d.query("SELECT rev,expected FROM overlay_revision WHERE id=1")!=[{"rev":0,"expected":0}]:raise RuntimeError("Role revision changed")
        expected_id=[{"role":role,"cut_id":cut_id,"schema_digest":fingerprint}]
        actual=d.query("SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1")
        if actual and actual!=expected_id:raise RuntimeError("Conflicting final identity")
        sequences={t:m["seq"] for t,m in meta.items() if m["role"]==role and m["seq"] is not None}
        current=({r["name"]:r["seq"] for r in d.query("SELECT name,seq FROM sqlite_sequence ORDER BY name")} if sequences else {})
        if set(current)!=set(sequences):raise RuntimeError("Sequence names differ")
        if actual:
            if current!=sequences:raise RuntimeError("Assigned role sequence differs")
            plans[role]=(expected_id,sequences,[])
        else:
            if any(current[t]!=0 for t in current):raise RuntimeError("Unassigned role sequence not provisional")
            sql=[("UPDATE sqlite_sequence SET seq=? WHERE name=?",[seq,t]) for t,seq in sorted(sequences.items())]
            sql.append(("INSERT INTO overlay_identity VALUES(1,?,?,?)",[role,cut_id,fingerprint]))
            plans[role]=(expected_id,sequences,sql)
    completed=[]
    if apply:
        for role,(expected,sequences,sql) in plans.items():
            idle()
            d=clients[role]
            if sql:d.batch(sql)
            if d.query("SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1")!=expected:raise RuntimeError("Identity readback differs")
            if sequences and {r["name"]:r["seq"] for r in d.query("SELECT name,seq FROM sqlite_sequence ORDER BY name")}!=sequences:raise RuntimeError("Sequence readback differs")
            completed.append(role)
        idle()
        # Detect changes to the immutable schema/sequence even if a rogue
        # administrative writer bypassed ordinary table mutation guards.
        _,after=schema_metadata(base)
        if after!=fingerprint:raise RuntimeError("Sealed metadata changed")
    return {"config":cfg,"ready_roles":completed,"planned_new_roles":[r for r,p in plans.items() if p[2]],"gate_closed":True,"baseline_writes":0,"activated":False}
