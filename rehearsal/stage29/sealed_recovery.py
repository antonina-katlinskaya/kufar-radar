"""Sealed recovery phase only. No automatic unseal, routing or gate changes."""
from . import trial_capacity as cap


def validate_sequences(initial, current, targets):
    def index(rows):
        out = {r["name"]: r["seq"] for r in rows}
        if len(out) != len(rows) or any(type(v) is not int or v < 0 for v in out.values()):
            raise RuntimeError("Invalid sequence inventory")
        return out
    start, now, end = map(index, (initial, current, targets))
    if start.keys() != now.keys() or start.keys() != end.keys():
        raise RuntimeError("Sequence inventory changed")
    if any(not start[k] <= now[k] <= end[k] for k in start):
        raise RuntimeError("Sequence outside recovery interval")


def budget(size, usage, reads, writes, rows, nbytes):
    if any(type(x) is not int or x < 0 for x in (reads, writes)):
        raise RuntimeError("Missing recovery metrics")
    if reads >= cap.ROLLBACK_READ_ALLOWANCE or writes >= cap.ROLLBACK_WRITE_ALLOWANCE:
        raise RuntimeError("Recovery allowance exhausted")
    return cap.check(size, usage, rows, nbytes)


def remaining(rb, base, meta, data, *, grouped=False, cfg=None):
    """Reserve growth only for records not already verified on the sealed source."""
    import json
    count = size = 0
    for table, part in data.items():
        m = meta[table]
        keys = [rb.key(m, row) for row in part["rows"] + part["deleted"]]
        current = rb.get_many(base, table, m, keys)
        rows = [row for row in part["rows"] if current.get(tuple(rb.key(m,row))) != row]
        deleted = [row for row in part["deleted"] if tuple(rb.key(m,row)) in current]
        count += len(rows) + len(deleted)
        part_left=dict(rows=rows, deleted=deleted, seq=part["seq"])
        from .grouped_return import compact_bir
        if grouped and (m["role"]=="ads" or (m["role"]=="bir" and compact_bir(cfg))):
            from .replay_values import materialize
            size+=256+materialize(m,part_left)[1]
        else:size+=len(json.dumps(part_left,ensure_ascii=False).encode())
    return count, size


def recover(account, token, analytics_token, cfg, initial_sequences, verify_exclusion,
            *, expected_plan=None):
    """Caller holds durable exclusive coordinator lease and independent backup.
    verify_exclusion must recheck both, including legacy and native writer fences.
    First call returns only a plan digest. Pin it externally across retries.
    """
    import json
    from . import trial_rollback as rb, return_store, grouped_return as gr
    from .runtime_entry import validate_config, SCHEMA_SQL, ORIGINAL, schema_metadata, digest
    from .prepare_inactive_roles import BINDINGS
    from .daily_checkpoint import account_usage
    from rehearsal.stage28.d1_overlay_transport import D1Rest

    validate_config(cfg)
    rb.require(cfg["bindings"] == BINDINGS, "Unexpected binding set")
    clients = {}
    for role, b in BINDINGS.items():
        clients[role] = D1Rest(account, token, b["id"], readonly=True,
                               expected_name=b["name"], allowed_ids={b["id"]})
    base = clients["baseline"]
    usage = account_usage(account, analytics_token)
    # Read-only discovery must not demand space for a hypothetical maximum.
    # Check actual rows and bytes before creating any writable connection.
    rows, nbytes = 0, 0
    journal = None

    def guard():
        rb.require(verify_exclusion(cfg) is True, "Missing exclusive fence or checkpoint")
        tracked = list(clients.values()) + ([journal] if journal is not None else [])
        rb.require(not any(d.uncertain_write for d in tracked), "Uncertain D1 result")
        read, written = (sum(d.metrics[k] for d in tracked)
                         for k in ("rows_read", "rows_written"))
        size=base._req("",None)["file_size"]
        if gr.active(cfg):
            budget(size,usage,read,written,0,0)
            return gr.remaining(size,usage,rows,nbytes,cfg)
        return budget(size,usage,read,written,rows,nbytes)

    def access(db):
        rb.require(any(db is d for d in clients.values()), "Foreign recovery client")

    def metadata():
        schema = base.query(SCHEMA_SQL)
        original = [r for r in schema if r["tbl_name"] in ORIGINAL
                    and not r["name"].startswith("stage29_")]
        rb.require(digest({"schema": original, "sequences": initial_sequences})
                   == cfg["schema_digest"], "Anchor schema or sequence drift")
        return schema_metadata(base, schema=schema)[0]

    def snapshot():
        meta = metadata()
        data = rb.plan(clients, cfg, meta, access=access,
                       max_rows=cap.MAX_TRIAL_ROWS, max_bytes=cap.MAX_TRIAL_BYTES)
        targets = [{"name": k, "seq": v["seq"]} for k, v in data.items() if v["seq"] is not None]
        validate_sequences(initial_sequences,
                           base.query("SELECT name,seq FROM sqlite_sequence ORDER BY name"), targets)
        return meta, data, digest({"config": cfg, "delta": data})

    guard()
    meta, data, fingerprint = snapshot()
    rows = sum(len(v["rows"]) + len(v["deleted"]) for v in data.values())
    nbytes = sum(len(json.dumps(v, ensure_ascii=False).encode()) for v in data.values())
    result = dict(plan_digest=fingerprint, rows=rows, serialized_bytes=nbytes,
                  source_still_sealed=True, gate_opened=False)
    rows, nbytes = remaining(rb, base, meta, return_store.physical(cfg,data),grouped=gr.active(cfg),cfg=cfg)
    guard()
    if expected_plan is None:
        return dict(result, applied=False)
    rb.require(expected_plan == fingerprint, "Changed recovery plan")
    from . import recovery_journal
    journal = recovery_journal.connect(account, token)
    def journal_guard():
        guard()
        rb.closed(clients, cfg)
        rb.require(rb.verify(base, ORIGINAL)[0]["cut_id"] == cfg["cut_id"], "Seal changed")
        rb.require(journal._req("", None)["file_size"] + 3*nbytes_total + 10_000_000
                   < cap.LIMIT-cap.MIN_REMAINING, "Insufficient recovery journal space")
    nbytes_total = result["serialized_bytes"]
    usage = account_usage(account, analytics_token)
    data = recovery_journal.stage(journal, cfg, data, expected_plan, journal_guard)
    result["journal_verified"] = True
    if return_store.enabled(cfg):
        from .return_snapshot import save
        journal.write_ceiling = 256 + cap.MAX_TRIAL_ROWS
        data,items = return_store.persist(journal,data,journal_guard)
        if gr.active(cfg):
            from .replay_values import materialize
            for t in data:
                if t in gr.ADS or (gr.compact_bir(cfg) and meta[t]["role"]=="bir"):
                    data[t]=materialize(meta[t],data[t])[0]
        save(dict(config=cfg,projected=data,payloads=items),fingerprint)
        usage=account_usage(account,analytics_token)
        journal_guard()
        result["return_payloads"] = len(items)
    writer = D1Rest(account, token, BINDINGS["baseline"]["id"], readonly=False,
                    expected_name=BINDINGS["baseline"]["name"],
                    allowed_ids={BINDINGS["baseline"]["id"]})
    writer.metrics.update(base.metrics)
    writer.write_ceiling = cap.ROLLBACK_WRITE_ALLOWANCE
    clients["baseline"] = base = writer

    def before_batch(statements):
        nonlocal usage, rows, nbytes
        usage = account_usage(account, analytics_token)
        current_size = base._req("", None)["file_size"]
        if current_size + 3*nbytes + cap.ROW_OVERHEAD*rows + 1_000_000 > cap.LIMIT-cap.MIN_REMAINING:
            rows, nbytes = remaining(rb, base, meta, data,grouped=gr.active(cfg),cfg=cfg)
        guard()
        rb.closed(clients, cfg)
        rb.require(rb.verify(base, ORIGINAL)[0]["cut_id"] == cfg["cut_id"], "Seal changed")

    summary = rb.reconcile(clients, cfg, meta, data, access=access, before_batch=before_batch)
    rb.require(snapshot()[2] == fingerprint, "Delta changed during recovery")
    rb.verify_reconciled(clients, cfg, meta, data)
    rows, nbytes = 0, 0
    guard()
    return dict(result, applied=True, **{k: summary[k] for k in ("batches", "mutations")})

def recover_from_anchor(account, token, analytics_token, anchor, digest, check_lease,
                        *, expected_plan=None):
    """Require an independently pinned digest and actual external writer exclusion."""
    from .sparse_checkpoint import load_anchor_manifest
    from .writer_control import parked
    manifest, _ = load_anchor_manifest(anchor, digest)
    cfg = manifest["config"]
    initial = manifest["initial_sequences"]
    if not initial or not parked():
        raise RuntimeError("Anchor counters missing or external writers active")

    def excluded(active):
        return active == cfg and check_lease(cfg, digest) is True

    result = recover(account, token, analytics_token, cfg, initial, excluded,
                     expected_plan=expected_plan)
    if not excluded(cfg) or not parked():
        raise RuntimeError("Lost exclusion after sealed replay")
    return result
