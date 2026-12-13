"""Durable idempotency for relay delivery of an identical scheduled slot.
The table belongs to shared control storage, not historical data. A failed
job may retry; an uncertain job remains active and must be reconciled.
"""
from datetime import datetime,timezone
DDL="CREATE TABLE stage29_tick_runs(kind TEXT NOT NULL,slot TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN ('running','completed','failed')),run_id TEXT NOT NULL,PRIMARY KEY(kind,slot)) WITHOUT ROWID"
def validate_slot(kind,slot):
    if kind not in ("bir","bridge"):raise ValueError("Invalid relay kind")
    d=datetime.fromisoformat(slot.replace("Z","+00:00"))
    if d.tzinfo is None or d.utcoffset().total_seconds()!=0 or d.second or d.microsecond or d.minute%15!=(0 if kind=="bir" else 2):raise ValueError("Invalid relay slot")
    return d.astimezone(timezone.utc).isoformat()
def claim(rt,kind,slot):
    if rt.owner is None:raise RuntimeError("Scope must be admitted before claiming a tick")
    slot=validate_slot(kind,slot);db=rt.clients["shared"]
    rows=db.query("SELECT state,run_id FROM stage29_tick_runs WHERE kind=? AND slot=?",[kind,slot])
    if rows and rows[0]["state"]=="completed":return None
    if rows and rows[0]["state"]!="failed":raise RuntimeError("Unconfirmed previous tick")
    db.execute("INSERT INTO stage29_tick_runs(kind,slot,state,run_id) VALUES(?,?,'running',?) ON CONFLICT(kind,slot) DO UPDATE SET state='running',run_id=excluded.run_id WHERE stage29_tick_runs.state='failed'",[kind,slot,rt.owner])
    if db.query("SELECT state,run_id FROM stage29_tick_runs WHERE kind=? AND slot=?",[kind,slot])!=[{"state":"running","run_id":rt.owner}]:raise RuntimeError("Tick claim not confirmed")
    return kind,slot
def release_tick(rt,tick,success):
    if rt.owner is None:raise RuntimeError("No admitted owner")
    if any(getattr(c,"uncertain_write",False) for c in rt.clients.values()):raise RuntimeError("Uncertain write; tick and owner retained")
    kind,slot=tick;db=rt.clients["shared"];state="completed" if success else "failed"
    current=db.query("SELECT state,run_id FROM stage29_tick_runs WHERE kind=? AND slot=?",[kind,slot])
    if current!=[{"state":"running","run_id":rt.owner}]:raise RuntimeError("Tick owner differs")
    # Tick completion and admission release are one physical D1 transaction.
    db.batch([("UPDATE stage29_tick_runs SET state=? WHERE kind=? AND slot=? AND run_id=? AND state='running'",[state,kind,slot,rt.owner]),
              ("DELETE FROM cutover_owners WHERE run_id=? AND epoch=? AND mode='overlay'",[rt.owner,rt.cfg["epoch"]])])
    if db.query("SELECT state,run_id FROM stage29_tick_runs WHERE kind=? AND slot=?",[kind,slot])!=[{"state":state,"run_id":rt.owner}]:raise RuntimeError("Tick completion not confirmed")
    if any(r["run_id"]==rt.owner for r in rt.gate.state()[1]):raise RuntimeError("Owner release not confirmed")
    rt.owner=None
