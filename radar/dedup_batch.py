"""SQLite rehearsal for bounded, reversible Radar deduplication.

No network, no production D1 transport. A batch commits only after verification.
"""
from contextlib import contextmanager
from .radar_raw_storage import pointer_info, resolve_pointer

MAX_BATCH = 200

@contextmanager
def atomic(db):
    if db.in_transaction:
        raise RuntimeError("Batch requires its own transaction")
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise

def _validate_batch(items):
    items = list(items)
    if not 1 <= len(items) <= MAX_BATCH or len({x[1] for x in items}) != len(items):
        raise ValueError("Invalid batch size or duplicate row")
    return items

def _source(db, item, latest):
    rid, owner, vid, digest, pointer = item
    ref = pointer_info(pointer)
    if ref is None or ref["version_id"] != vid or ref["sha256"] != digest:
        raise ValueError("Invalid plan reference")
    target = db.execute("SELECT ad_id,raw_json FROM kufar_versions WHERE id=?", (vid,)).fetchone()
    if target is None or target[0] != owner:
        raise ValueError("Version unavailable or owner changed")
    original = target[1]
    resolve_pointer(ref, original)
    if latest:
        row = db.execute("SELECT id FROM kufar_versions WHERE ad_id=? ORDER BY id DESC LIMIT 1", (owner,)).fetchone()
        if row != (vid,):
            raise ValueError("Latest version changed")
    if len(pointer.encode()) >= len(original.encode()):
        raise ValueError("No storage saving")
    return original

def _current(db, item):
    rid, owner, *_ = item
    rows = db.execute("SELECT ad_id,active,raw_json FROM kufar_ads WHERE ad_id=?", (owner,)).fetchall()
    row = rows[0] if len(rows)==1 else None
    if row is None or row[:2] != (owner, 0):
        raise ValueError("Card changed identity or became active")
    return row[2]

def _replace(db, item, old, new):
    rid, owner, *_ = item
    n = db.execute("UPDATE kufar_ads SET raw_json=? WHERE ad_id=? AND active=0 AND raw_json=?",
                   (new, owner, old)).rowcount
    if n != 1 or _current(db, item) != new:
        raise ValueError("Compare-and-swap verification failed")

def run_batch(db, items, *, reverse=False, inject_failure_after=None):
    """Apply or reverse atomically. Repeats are no-ops; concurrent edits fail closed."""
    items = _validate_batch(items)
    changed = 0
    with atomic(db):
        for item in items:
            original = _source(db, item, latest=not reverse)
            pointer = item[4]
            old, new = (pointer, original) if reverse else (original, pointer)
            current = _current(db, item)
            if current == new:
                continue
            if current != old:
                raise ValueError("Card payload changed; refusing overwrite")
            _replace(db, item, old, new)
            changed += 1
            if inject_failure_after == changed:
                raise RuntimeError("Injected batch failure")
        for item in items:
            expected = _source(db, item, latest=False) if reverse else item[4]
            if _current(db, item) != expected:
                raise ValueError("Final batch verification failed")
    return changed

def batches(items):
    for start in range(0, len(items), MAX_BATCH):
        yield items[start:start+MAX_BATCH]

def storage_stats(db):
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    free = db.execute("PRAGMA freelist_count").fetchone()[0]
    return {"page_size":page_size, "allocated_bytes":pages*page_size,
            "reusable_bytes":free*page_size, "occupied_bytes":(pages-free)*page_size}
