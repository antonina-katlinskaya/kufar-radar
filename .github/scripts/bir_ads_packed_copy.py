"""Deterministic packed archive plan for every kufar_ads_live row.

All payloads and profile indexes are built from the verified local SQLite snapshot.
No Cloudflare API calls are made here.
"""
import collections
import gzip
import hashlib
import json
import os
from datetime import datetime, timezone

import bir_compact_copy_plan as p
import bir_compact_copy_bootstrap as b
from bir_ads_packed_model import fingerprint, pack_block, MAX_ROWS, MAX_COMPRESSED_BYTES

ADS = "kufar_ads_live"
BLOCKS = "kufar_ads_cold_blocks"
PROFILE_INDEX = "kufar_ads_profile_index"
INDEX_VERSION = 1
INDEX_MAX_IDS = 3000
INDEX_MAX_COMPRESSED_BYTES = 30000
EXPECTED_FIELDS = ("rowid","ad_id","profile_id","observed_at","list_time","price_eur","price_byn","area","rooms","floor","address","title","url","raw_json","first_seen","last_seen","present")
BLOCK_FIELDS = ("bucket_id","block_no","membership","payload","sha256","row_count")
INDEX_FIELDS = ("profile_id","block_no","payload","sha256","archived_count","active_count","inactive_count","updated_at")
BLOCK_KEYS = ("bucket_id","block_no")
INDEX_KEYS = ("profile_id","block_no")
BLOCK_VERIFY_FIELDS = ("bucket_id","block_no","membership_hex","payload_hex","sha256","row_count")
INDEX_VERIFY_FIELDS = ("profile_id","block_no","payload_hex","sha256","archived_count","active_count","inactive_count","updated_at")
UPDATED_AT = os.environ.get("BIR_SNAPSHOT_DATE", "2026-12-18") + "T00:00:00Z"

def _sql_lines(table, fields, rows):
    prefix = "INSERT INTO " + p.q(table) + "(" + ",".join(map(p.q, fields)) + ") VALUES("
    lines = [prefix + ",".join(p.literal(v) for v in row) + ")" for row in rows]
    if any(len((line + ";").encode()) > p.MAX_SQL_BYTES for line in lines):
        raise RuntimeError("Packed archive SQL statement exceeds D1 limit: " + table)
    return lines

def _profile_index_rows(rows, fields):
    ad_pos = fields.index("ad_id")
    profile_pos = fields.index("profile_id")
    present_pos = fields.index("present")
    profiles = collections.defaultdict(lambda: {"active": [], "inactive": []})
    for row in rows:
        ad_id = str(row[ad_pos])
        profile_id = str(row[profile_pos])
        if not ad_id or not profile_id:
            raise RuntimeError("Packed ad archive row has empty ad_id/profile_id")
        state = "active" if int(row[present_pos]) == 1 else "inactive"
        profiles[profile_id][state].append(ad_id)
    result = []
    for profile_id, state in sorted(profiles.items()):
        active = sorted(state["active"])
        inactive = sorted(state["inactive"])
        if len(active) != len(set(active)) or len(inactive) != len(set(inactive)):
            raise RuntimeError("Duplicate ad_id in profile index: " + profile_id)
        if set(active).intersection(inactive):
            raise RuntimeError("Ad appears active and inactive in profile index: " + profile_id)
        entries = [(True, value) for value in active] + [(False, value) for value in inactive]
        pending = [entries[i:i+INDEX_MAX_IDS] for i in range(0, len(entries), INDEX_MAX_IDS)]
        block_no = 0
        while pending:
            part = pending.pop(0)
            block_active = [value for is_active, value in part if is_active]
            block_inactive = [value for is_active, value in part if not is_active]
            raw = json.dumps(
                {"v": INDEX_VERSION, "active": block_active, "inactive": block_inactive},
                ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode()
            payload = gzip.compress(raw, compresslevel=9, mtime=0)
            if len(payload) > INDEX_MAX_COMPRESSED_BYTES:
                if len(part) < 2:
                    raise RuntimeError("Single profile index entry exceeds safe compressed size")
                middle = len(part) // 2
                pending = [part[:middle], part[middle:]] + pending
                continue
            digest = hashlib.sha256(raw).hexdigest()
            result.append((
                profile_id, block_no, payload, digest, len(part),
                len(block_active), len(block_inactive), UPDATED_AT
            ))
            block_no += 1
    return result

def build_ads_archive(db, expected_rows=None):
    fields, keys, fp_fields, nindexes = p.shape(db, ADS)
    if tuple(fields) != EXPECTED_FIELDS:
        raise RuntimeError("Source ads field order differs from packed archive runtime contract: " + repr(fields))
    rows = [tuple(row) for row in p.ordered(db, ADS, fields, keys)]
    if expected_rows is not None and len(rows) != int(expected_rows):
        raise RuntimeError("Source ads row count differs from verified manifest")
    ad_pos = fields.index("ad_id")
    buckets = collections.defaultdict(list)
    for row in rows:
        bucket, tag = fingerprint(row[ad_pos])
        buckets[bucket].append(row)

    block_rows = []
    restored_ids = set()
    restored_count = 0
    for bucket, bucket_rows in sorted(buckets.items()):
        start = 0
        block_no = 0
        while start < len(bucket_rows):
            end = min(start + MAX_ROWS, len(bucket_rows))
            while True:
                part = bucket_rows[start:end]
                payload, digest = pack_block(part)
                if len(payload) <= MAX_COMPRESSED_BYTES:
                    break
                end = start + max(1, (end - start) // 2)
            membership = b"".join(sorted(fingerprint(row[ad_pos])[1] for row in part))
            if len(membership) != len(part) * 8:
                raise RuntimeError("Packed archive membership size mismatch")
            block_rows.append((bucket, block_no, membership, payload, digest, len(part)))
            raw = gzip.decompress(payload)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise RuntimeError("Packed archive block checksum mismatch")
            unpacked = [tuple(value) for value in json.loads(raw)]
            if unpacked != part:
                raise RuntimeError("Packed archive block is not lossless")
            for restored in unpacked:
                restored_id = str(restored[ad_pos])
                if restored_id in restored_ids:
                    raise RuntimeError("Duplicate ad_id across packed archive blocks: " + restored_id)
                restored_ids.add(restored_id)
                restored_count += 1
            start = end
            block_no += 1

    source_ids = {str(row[ad_pos]) for row in rows}
    if restored_count != len(rows) or restored_ids != source_ids:
        raise RuntimeError("Packed archive does not reconstruct the exact source snapshot")

    index_rows = _profile_index_rows(rows, fields)
    active = sum(1 for row in rows if int(row[fields.index("present")]) == 1)
    inactive = len(rows) - active
    index_ids = 0
    for profile_id, block_no, payload, digest, count, active_count, inactive_count, updated_at in index_rows:
        raw = gzip.decompress(payload)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise RuntimeError("Profile index checksum mismatch")
        state = json.loads(raw)
        if state.get("v") != INDEX_VERSION or len(state.get("active", [])) + len(state.get("inactive", [])) != count:
            raise RuntimeError("Profile index count/shape mismatch")
        index_ids += count
    if index_ids != len(rows):
        raise RuntimeError("Profile index does not cover every archived ad exactly once")

    return {
        "source_fields": fields,
        "source_keys": keys,
        "source_indexes": nindexes,
        "source_rows": len(rows),
        "active_rows": active,
        "inactive_rows": inactive,
        "block_rows": block_rows,
        "profile_index_rows": index_rows,
        "profile_count": len({str(row[fields.index("profile_id")]) for row in rows}),
    }

def make_archive_parts(archive, start_part_id, part_size=100):
    if not 1 <= int(part_size) <= 500:
        raise ValueError("Packed archive part size must be 1..500")
    parts = []
    prepared = {}
    groups = (
        (BLOCKS, BLOCK_FIELDS, BLOCK_KEYS, BLOCK_VERIFY_FIELDS, archive["block_rows"], "blocks"),
        (PROFILE_INDEX, INDEX_FIELDS, INDEX_KEYS, INDEX_VERIFY_FIELDS, archive["profile_index_rows"], "index")
    )
    part_id = int(start_part_id)
    for table, fields, keys, verify_fields, rows, kind in groups:
        for offset in range(0, len(rows), part_size):
            chunk = rows[offset:offset+part_size]
            lines = _sql_lines(table, fields, chunk)
            source_rows = sum(int(row[5]) for row in chunk) if kind == "blocks" else 0
            verify_rows = []
            if kind == "blocks":
                for bucket, block_no, membership, payload, digest, row_count in chunk:
                    verify_rows.append((bucket, block_no, membership.hex().upper(), payload.hex().upper(), digest, row_count))
            else:
                for profile_id, block_no, payload, digest, archived_count, active_count, inactive_count, updated_at in chunk:
                    verify_rows.append((profile_id, block_no, payload.hex().upper(), digest, archived_count, active_count, inactive_count, updated_at))
            part = {
                "part": part_id,
                "stage": "data",
                "table": table,
                "rows": len(chunk),
                "source_rows": source_rows,
                "estimated_row_and_index_writes": len(chunk),
                "sha256": hashlib.sha256(b.sql_bytes(lines)).hexdigest()
            }
            parts.append(part)
            prepared[part_id] = {
                "table": table,
                "keys": list(keys),
                "fields": list(fields),
                "verify_fields": list(verify_fields),
                "lines": lines,
                "expected": verify_rows
            }
            part_id += 1
    return parts, prepared
