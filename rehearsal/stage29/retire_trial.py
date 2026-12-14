"""Terminal rollback only. Block late writes before retiring uncertain owners."""
import re
from .d1_cutover_gate import RemoteGate

ROLES = ("shared","bridge","bir","ads")
CONTROL = {"cutover_control","cutover_owners","stage29_tick_runs","overlay_revision"}
PREFIX = "stage29_retired_"


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def guards(db, role):
    rows = db.query("SELECT name FROM sqlite_schema WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' AND name<>'_cf_KV' ORDER BY name")
    tables = {r["name"] for r in rows}
    require({"overlay_identity","overlay_revision"} <= tables, "Missing control schema")
    if role == "shared":
        require(CONTROL <= tables, "Incomplete shared gate")
        tables -= CONTROL | {'stage29_session'}
    result = {}
    for table in sorted(tables):
        require(re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*",table), "Unexpected table name")
        for op in ("INSERT","UPDATE","DELETE"):
            name = PREFIX + op.lower() + "_" + table
            result[name] = (f'CREATE TRIGGER "{name}" BEFORE {op} ON "{table}" '
                            "BEGIN SELECT RAISE(ABORT,'retired trial'); END")
    require(0 < len(result) <= 100, "Retirement exceeds D1 batch limits")
    return result


def installed(db):
    return {r["name"]:r["sql"] for r in db.query(
        "SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND name GLOB 'stage29_retired_*'")}


def retire(clients, cfg, check_exclusive, save_evidence, *, baseline=None):
    """No reopening. Caller verifies anchor, routing, budget, lease and destination IDs.
    Evidence sink must confirm an independent readback of the exact evidence.
    """
    require(set(clients)==set(ROLES), "Only delta databases accepted")
    shared = clients["shared"]
    gate = RemoteGate(shared)
    expected = dict(mode="overlay",epoch=cfg["epoch"],closed=1)

    def check():
        require(check_exclusive(cfg) is True, "Exclusive recovery unavailable")
        require(gate.state()[0]==expected, "Trial gate must remain closed")
        require(baseline is not None or not clients["ads"].query("SELECT ad_id FROM pending_proposals LIMIT 1"),
                "Drain proposals before terminal retirement")

    check()
    all_guards = {}
    for role in ROLES:
        db = clients[role]
        require(db.query("SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1")
                ==[dict(role=role,cut_id=cfg["cut_id"],schema_digest=cfg["schema_digest"])],
                "Unexpected trial identity")
        all_guards[role] = guards(db,role)
        present = installed(db)
        require(not present or present==all_guards[role], "Conflicting retirement guards")

    # Freeze every role before settling any interrupted proposal.
    for role in ("ads","bridge","bir","shared"):
        db = clients[role]
        check()
        if not installed(db):
            statements = [(sql,[]) for sql in all_guards[role].values()]
            if role=="ads" and baseline is None:
                # UPDATE on a nonempty queue hits the new BEFORE UPDATE trigger.
                require(len(statements)<100, "No room for atomic queue check")
                statements.append(("UPDATE pending_proposals SET ad_id=ad_id",[]))
            db.batch(statements)
        require(installed(db)==all_guards[role], "Retirement readback differs")

    check()
    if baseline is not None:
        from .frozen_queue import settle
        def lease():
            check()
            return True
        settle(dict(clients,baseline=baseline),cfg,lease)
    require(not clients["ads"].query("SELECT ad_id FROM pending_proposals LIMIT 1"),"Unsettled proposals")
    state, owners = gate.state()
    ticks = shared.query("SELECT kind,slot,run_id FROM stage29_tick_runs WHERE state='running' ORDER BY kind,slot")
    ids = {o["run_id"] for o in owners}
    require(state==expected and all(o["epoch"]==cfg["epoch"] and o["mode"]=="overlay" for o in owners)
            and all(t["run_id"] in ids for t in ticks), "Inconsistent in-flight work")
    evidence = dict(config=cfg, owners=owners, interrupted=ticks,
                    guarded_tables={r:len(v)//3 for r,v in all_guards.items()})
    require(save_evidence(evidence)==evidence, "Missing retirement receipt")
    check()
    require(gate.state()==(expected,owners), "Owner changed during confirmation")
    for role in ROLES:
        require(installed(clients[role])==all_guards[role], "Retirement guard lost")
    changes = [("UPDATE stage29_tick_runs SET state='failed' WHERE kind=? AND slot=? AND run_id=? AND state='running'",
                [t["kind"],t["slot"],t["run_id"]]) for t in ticks]
    changes += [("DELETE FROM cutover_owners WHERE run_id=? AND epoch=? AND mode='overlay'",
                 [o["run_id"],cfg["epoch"]]) for o in owners]
    require(len(changes)<=100, "Too many outstanding operations")
    if changes:
        shared.batch(changes)
    require(gate.state()==(expected,[]) and not shared.query(
        "SELECT run_id FROM stage29_tick_runs WHERE state='running' LIMIT 1"), "Incomplete retirement")
    return evidence


def retire_from_anchor(account, token, analytics_token, anchor, digest, check_lease, save_evidence):
    from .sparse_checkpoint import load_anchor_manifest
    from .writer_control import parked
    from .prepare_inactive_roles import BINDINGS
    from .runtime_entry import validate_config, ORIGINAL
    from .baseline_freeze import verify
    from .daily_checkpoint import account_usage
    from .trial_capacity import check
    from rehearsal.stage28.d1_overlay_transport import D1Rest
    manifest, _ = load_anchor_manifest(anchor, digest)
    cfg = validate_config(manifest["config"])
    require(cfg["bindings"]==BINDINGS and manifest.get("initial_sequences"), "Incomplete anchor")
    require(parked() and check_lease(cfg,digest) is True, "External exclusion missing")

    def db(role):
        item = BINDINGS[role]
        return D1Rest(account,token,item["id"],readonly=role=="baseline",
                      expected_name=item["name"],allowed_ids={item["id"]})

    base = db("baseline")
    check(base._req("",None)["file_size"],account_usage(account,analytics_token),0,0)
    require(verify(base,ORIGINAL)[0]["cut_id"]==cfg["cut_id"], "Baseline seal differs")
    clients = {role:db(role) for role in ROLES}
    evidence = retire(clients,cfg,lambda c:check_lease(c,digest),save_evidence,baseline=base)
    require(parked() and check_lease(cfg,digest) is True, "Exclusion lost before recovery")
    return evidence
