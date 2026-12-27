"""Experimental Radar history archive; no production writer or scheduler.
Archive the exact stored UTF-8 value (including its gzip envelope).
The caller must serialize archive writes with Bir and supply independently
verified durable backup, raw source SQL and a compare-and-swap adapter.
"""
import copy
import hashlib
import json
from datetime import datetime, timezone

from .archive_shards import valid_name
from .radar_raw_storage import unpack_text
from .raw_payload import read_archive_records, store_packed_records, read_archived_payload

KEY = "_radar_history_ref"
TABLES = frozenset(("kufar_versions", "bir_versions"))
RAW_COLUMNS = ("raw_json", "kufar_raw_json", "bir_raw_json")
PROJECTION = ("category", "cat", "category_id")


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def pointer(value, archive):
    if not valid_name(archive):
        raise ValueError("Invalid archive")
    obj = json.loads(unpack_text(value))
    if not isinstance(obj, dict) or any(k in obj for k in
            (KEY, "_radar_raw_ref", "_radar_return_sha256", "_radar_raw_v")):
        raise ValueError("Expected original JSON object")
    return json.dumps({KEY: {"v": 1, "archive": archive, "sha256": digest(value)},
                       **{k: obj[k] for k in PROJECTION if k in obj}},
                      ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def reference(value):
    if not isinstance(value, str) or KEY not in value:
        return None
    obj = json.loads(value)
    if not isinstance(obj, dict) or KEY not in obj:
        return None
    ref = obj[KEY]
    if (not isinstance(ref, dict) or set(ref) != {"v", "archive", "sha256"}
        or type(ref["v"]) is not int or ref["v"] != 1
        or not valid_name(ref["archive"]) or not isinstance(ref["sha256"], str)
        or len(ref["sha256"]) != 64 or any(c not in "0123456789abcdef" for c in ref["sha256"])):
        raise ValueError("Invalid Radar archive reference")
    return ref


def restore_exact(value, reader=read_archived_payload):
    ref = reference(value)
    if ref is None:
        return value
    raw = reader(ref["sha256"], ref["archive"])
    if not isinstance(raw, str) or digest(raw) != ref["sha256"]:
        raise ValueError("Radar archive integrity failure")
    if json.loads(pointer(raw, ref["archive"])) != json.loads(value):
        raise ValueError("Radar archive projection mismatch")
    return raw


def decode_history(value, reader=read_archived_payload):
    return unpack_text(restore_exact(value, reader))


def decode_history_rows(rows, loader=None):
    """Resolve each archive once per result and batch lookups by digest."""
    if loader is None:
        from .archive_shards import resolve_archive
        from .d1 import D1
        def loader(archive, hashes):
            return read_archive_records(D1(database_id=resolve_archive(archive)).query, hashes)
    groups = {}
    for row in rows:
        for key in RAW_COLUMNS:
            ref = reference(row.get(key))
            if ref:
                groups.setdefault(ref["archive"], set()).add(ref["sha256"])
    resolved = {}
    for archive, hashes in groups.items():
        records = loader(archive, sorted(hashes))
        for rec in records:
            identity = (archive, rec["sha256"])
            if identity in resolved or rec["sha256"] not in hashes:
                raise ValueError("Unexpected archive lookup result")
            resolved[identity] = rec["payload"]
        if any((archive, h) not in resolved for h in hashes):
            raise ValueError("Missing Radar archive payload")
    for row in rows:
        for key in RAW_COLUMNS:
            if key in row:
                row[key] = decode_history(row[key], lambda h, a: resolved[(a,h)])
    return rows


def archive_batch(table, rows, archive, query, batches, backup_readback, cas):
    """Bounded candidate. backup_readback(entries) must return the independently
    retrieved exact entries; cas(table,id,old,new) must be atomic, return bool.
    All source writes occur AFTER complete archive and backup verification.
    No source row is removed. Orphan archive records after a failed CAS are safe.
    """
    if table not in TABLES or not valid_name(archive) or len(rows) > 200:
        raise ValueError("Invalid candidate batch")
    entries, records = [], {}
    now = datetime.now(timezone.utc).isoformat()
    seen = set()
    for row in rows:
        rid, old = row["id"], row["raw_json"]
        if type(rid) is not int or rid in seen:
            raise ValueError("Invalid or duplicate history ID")
        seen.add(rid)
        if old is None or reference(old) is not None:
            continue
        new = pointer(old, archive)
        if len(new.encode("utf-8")) >= len(old.encode("utf-8")):
            continue
        h = digest(old)
        record = {"sha256": h, "payload": old, "payload_bytes": len(old.encode("utf-8")), "created_at": now}
        if h in records and records[h]["payload"] != old:
            raise ValueError("Hash collision")
        records[h] = record
        entries.append({"table": table, "id": rid, "original": old, "pointer": new})
    if not entries:
        return {"archived": 0, "bytes_saved": 0, "conflicts": 0}
    # Keep one block comfortably below D1's row/query size limits; backend
    # adapters must additionally enforce real measured quotas.
    if sum(r["payload_bytes"] for r in records.values()) > 300_000:
        raise ValueError("Batch byte cap exceeded")
    store_packed_records(query, batches, list(records.values()))
    verified = {r["sha256"]: r["payload"] for r in read_archive_records(query, list(records))}
    for e in entries:
        if restore_exact(e["pointer"], lambda h, a: verified[h]) != e["original"]:
            raise ValueError("Archive readback differs")
    if backup_readback(copy.deepcopy(entries)) != entries:
        raise ValueError("Independent backup readback differs")
    saved = count = conflicts = 0
    for e in entries:
        if cas(table, e["id"], e["original"], e["pointer"]):
            count += 1
            saved += len(e["original"].encode()) - len(e["pointer"].encode())
        else:
            conflicts += 1
    return {"archived": count, "bytes_saved": saved, "conflicts": conflicts}


def restore_row(table, row, reader, cas):
    if table not in TABLES:
        raise ValueError("Invalid history table")
    old = row["raw_json"]
    if reference(old) is None:
        return False
    return cas(table, row["id"], old, restore_exact(old, reader))
