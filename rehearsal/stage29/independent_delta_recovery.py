"""Independent exact delta journal and LOCAL reconstruction for stage29.

This target is not an active role and is never a replacement for an anchored
baseline. It cannot open a gate, change routes, or write to Bir History.
A current, independently verified final anchor (not an earlier compact
snapshot) and its externally pinned fingerprint are required for replay.
"""
import contextlib, json, os, re, sqlite3, tempfile
from pathlib import Path
from . import recovery_journal as journal
from .runtime_entry import ORIGINAL, canonical, digest
from rehearsal.stage27.verify import database_fingerprint, q, unistr
from rehearsal.stage28.overlay_runtime import APPEND, upsert_sql
from rehearsal.stage28.d1_overlay_transport import D1Rest

DEST = "4030d7f6-e1a3-48c0-a4ed-c3cf1d080a64"
NAME = "bir-stage29-compact-recovery"
MAX_ROWS = 656
MAX_BYTES = 1500000

def require(ok, message):
    if not ok:
        raise RuntimeError(message)

def connect(account, token, *, readonly=True):
    db = D1Rest(account, token, DEST, readonly=readonly,
                 expected_name=NAME, allowed_ids={DEST})
    if not readonly:
        db.write_ceiling = 256
    return db

def target(db):
    # Local fixtures are allowed; a remote client must be pinned to slot ten.
    if isinstance(db, D1Rest):
        require(db.url.endswith("/database/" + DEST), "Wrong independent store")

def check_plan(cfg, data, expected):
    require(set(data) == ORIGINAL, "Incomplete delta inventory")
    require(all(set(p) == {"rows", "deleted", "seq"} and
                isinstance(p["rows"], list) and isinstance(p["deleted"], list)
                for p in data.values()), "Invalid delta structure")
    require(sum(len(p["rows"]) + len(p["deleted"]) for p in data.values()) <= MAX_ROWS,
            "Delta row limit")
    require(sum(len(json.dumps(p, ensure_ascii=False).encode()) for p in data.values())
            <= MAX_BYTES, "Delta byte limit")
    require(digest(dict(config=cfg, delta=data)) == expected, "Unpinned delta")

def read(db, cfg, expected):
    target(db)
    require({r["name"]: r["sql"] for r in db.query(
        "SELECT name,sql FROM sqlite_schema WHERE name GLOB 'stage29_return_*'")}
        == journal.SCHEMA, "Independent journal schema changed")
    cut = cfg["cut_id"]
    header = db.query("SELECT body FROM stage29_return_parts WHERE cut=? AND part=-1", [cut])
    require(len(header) == 1, "Incomplete independent journal")
    h = json.loads(header[0]["body"])
    require(set(h) == {"plan", "parts", "sha256"} and h["plan"] == expected
            and type(h["parts"]) is int and 0 < h["parts"] <= 180, "Wrong journal header")
    rows = db.query("SELECT part,body FROM stage29_return_parts WHERE cut=? ORDER BY part", [cut])
    require([r["part"] for r in rows] == list(range(-1, h["parts"])), "Journal parts differ")
    data = json.loads("".join(r["body"] for r in rows[1:]))
    require(digest(data) == h["sha256"], "Journal content differs")
    check_plan(cfg, data, expected)
    return data

def store(db, cfg, data, expected, guard):
    target(db)
    check_plan(cfg, data, expected)
    guard()
    if isinstance(db, D1Rest):
        require(db._req("", None)["file_size"] + 3*MAX_BYTES + 1000000
                < 500000000 - 7000000, "Independent store capacity")
    journal.stage(db, cfg, data, expected, guard)
    require(read(db, cfg, expected) == data, "Independent readback differs")
    guard()

def fingerprint(db):
    import hashlib
    return hashlib.sha256(canonical(database_fingerprint(db))).hexdigest()

def restore_local(source, destination, cfg, data, expected_plan, expected_source):
    """Apply exact final delta to a separate pinned SQLite anchor copy.

    Source stays read-only; only a verified complete copy is published.
    Original schema, trigger guards, historical keys and sequences are
    preserved. This is NOT a live Cloudflare rollback or runtime activation.
    """
    check_plan(cfg, data, expected_plan)
    require(isinstance(expected_source, str) and
            re.fullmatch("[0-9a-f]{64}", expected_source), "Missing anchor fingerprint")
    source, destination = Path(source).resolve(), Path(destination).resolve()
    require(source.is_file() and not destination.exists(), "Refuse missing source or overwrite")
    def opened(path, readonly=False):
        db = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True) if readonly else sqlite3.connect(str(path))
        db.create_function("unistr", 1, unistr, deterministic=True)
        return db
    with contextlib.closing(opened(source, True)) as src:
        require(fingerprint(src) == expected_source, "Wrong anchor fingerprint")
        with tempfile.TemporaryDirectory(prefix="stage29-local-", dir=destination.parent) as tmp:
            copy = Path(tmp)/"recovered.sqlite"
            with contextlib.closing(opened(copy)) as dst:
                src.backup(dst)
                before = database_fingerprint(dst)
                require(digest(before) == expected_source, "Anchor copy differs")
                require(set(before["tables"]) - {"_cf_KV", "stage29_baseline_seal"} == ORIGINAL
                        or set(before["tables"]) == ORIGINAL, "Wrong anchor table inventory")
                triggers = list(dst.execute(
                    "SELECT name,sql FROM sqlite_schema WHERE type='trigger' ORDER BY name"))
                def current(t, pk, k):
                    rows = dst.execute("SELECT * FROM "+q(t)+" WHERE "+
                        " AND ".join(q(c)+" IS ?" for c in pk), k).fetchall()
                    require(len(rows) <= 1, "Duplicate key")
                    return rows[0] if rows else None
                dst.execute("BEGIN IMMEDIATE")
                try:
                    for name, sql in triggers:
                        require(sql is not None, "Missing trigger definition")
                        dst.execute("DROP TRIGGER "+q(name))
                    for t in sorted(ORIGINAL):
                        p = data[t]
                        info = list(dst.execute("PRAGMA table_info("+q(t)+")"))
                        cols = [r[1] for r in info]
                        pk = [r[1] for r in sorted((x for x in info if x[5]), key=lambda x:x[5])]
                        require(pk, "Missing stable primary key")
                        live, dead = set(), set()
                        for row in p["rows"]:
                            require(set(row) == set(cols), "Row schema differs")
                            k = tuple(row[c] for c in pk)
                            require(k not in live, "Repeated live key")
                            live.add(k)
                            values = tuple(row[c] for c in cols)
                            previous = current(t, pk, k)
                            require(t not in APPEND or previous is None or previous == values,
                                    "Historical key collision")
                            if previous != values:
                                dst.execute(upsert_sql(t, cols, pk), values)
                            require(current(t, pk, k) == values, "Row readback differs")
                        for row in p["deleted"]:
                            require(set(row) == set(pk), "Tombstone key differs")
                            k = tuple(row[c] for c in pk)
                            require(t not in APPEND and k not in live and k not in dead,
                                    "Conflicting or historical deletion")
                            dead.add(k)
                            dst.execute("DELETE FROM "+q(t)+" WHERE "+
                                        " AND ".join(q(c)+" IS ?" for c in pk), k)
                            require(current(t, pk, k) is None, "Deletion readback differs")
                        initial = before["sequences"].get(t)
                        if p["seq"] is None:
                            require(initial is None, "Missing sequence")
                        else:
                            require(type(p["seq"]) is int and initial is not None and
                                    p["seq"] >= initial, "Sequence regressed")
                            actual = dst.execute("SELECT seq FROM sqlite_sequence WHERE name=?", [t]).fetchone()
                            require(actual is not None and actual[0] <= p["seq"], "Sequence exceeds plan")
                            dst.execute("UPDATE sqlite_sequence SET seq=? WHERE name=?", [p["seq"], t])
                    for _, sql in triggers:
                        dst.execute(sql)
                    after = database_fingerprint(dst)
                    require(after["schema_sha256"] == before["schema_sha256"], "Schema differs")
                    require(after["sequences"] == {t:data[t]["seq"] for t in ORIGINAL
                            if data[t]["seq"] is not None}, "Sequence inventory differs")
                    dst.commit()
                except BaseException:
                    dst.rollback()
                    raise
            require(fingerprint(src) == expected_source, "Anchor changed during reconstruction")
            # Atomic no-overwrite publication on the same filesystem.
            os.link(copy, destination)
    return {"rows": after["rows"], "fingerprint": digest(after),
            "source_unchanged": True, "production_writes": 0, "activated": False}
