"""Lossless versioned raw Kufar payload decoding; legacy JSON remains valid."""
import base64
import gzip
import hashlib
import json

from .archive_shards import FIRST_ID as ARCHIVE_DB_ID, valid_name, resolve_archive
ARCHIVE_NAME = "bir-raw-history-01"

def encode_archive_block(records):
    """Encode verified immutable archive rows as one deterministic gzip block."""
    normalized=[]
    seen=set()
    for row in records:
        payload=row["payload"]
        raw=payload.encode("utf-8")
        digest=hashlib.sha256(raw).hexdigest()
        if digest != row["sha256"] or len(raw) != row["payload_bytes"]:
            raise ValueError("Archive block input integrity mismatch")
        if digest in seen:
            raise ValueError("Duplicate payload in archive block")
        seen.add(digest)
        normalized.append({"sha256":digest,"payload":payload,"payload_bytes":len(raw),"created_at":row["created_at"]})
    if not normalized:
        raise ValueError("Empty archive block")
    body=json.dumps(normalized,ensure_ascii=False,separators=(",",":")).encode("utf-8")
    return gzip.compress(body,compresslevel=9,mtime=0)


def decode_archive_block(blob):
    """Decode a packed block and verify every original payload."""
    rows=json.loads(gzip.decompress(blob))
    if not isinstance(rows,list) or not rows:
        raise ValueError("Invalid archive block")
    seen=set()
    for row in rows:
        raw=row["payload"].encode("utf-8")
        if len(raw)!=row["payload_bytes"] or hashlib.sha256(raw).hexdigest()!=row["sha256"] or row["sha256"] in seen:
            raise ValueError("Archive block integrity mismatch")
        seen.add(row["sha256"])
    return rows


def read_archive_records(query, hashes):
    """Read legacy or packed records, preserving original payload bytes."""
    hashes = list(dict.fromkeys(hashes))
    if not hashes:
        return []
    marks = ",".join("?" for _ in hashes)
    records = query("SELECT sha256,payload,payload_bytes FROM raw_payloads WHERE sha256 IN ("+marks+")", hashes)
    found = {r["sha256"]: r for r in records}
    missing = [h for h in hashes if h not in found]
    if missing:
        schema = query("SELECT name FROM sqlite_schema WHERE type='table' AND name IN ('raw_payload_blocks','raw_payload_lookup')", [])
        if {r["name"] for r in schema} != {"raw_payload_blocks","raw_payload_lookup"}:
            raise ValueError("Archived raw payload missing")
        marks = ",".join("?" for _ in missing)
        links = query("SELECT sha256,block_id,position FROM raw_payload_lookup WHERE sha256 IN ("+marks+")", missing)
        blocks = {}
        for link in links:
            bid = link["block_id"]
            if bid not in blocks:
                rows = query("SELECT hex(payload) AS h FROM raw_payload_blocks WHERE id=?", [bid])
                if len(rows) != 1:
                    raise ValueError("Archive block missing")
                blocks[bid] = json.loads(gzip.decompress(bytes.fromhex(rows[0]["h"])))
            pos = link["position"]
            entries = blocks[bid]
            if not isinstance(entries,list) or not isinstance(pos,int) or not 0 <= pos < len(entries):
                raise ValueError("Invalid archive block position")
            row = entries[pos]
            if row["sha256"] != link["sha256"]:
                raise ValueError("Archive block identity mismatch")
            found[row["sha256"]] = row
    if set(found) != set(hashes):
        raise ValueError("Archived raw payload missing")
    for row in found.values():
        payload = row["payload"].encode("utf-8")
        if len(payload) != row["payload_bytes"] or hashlib.sha256(payload).hexdigest() != row["sha256"]:
            raise ValueError("Archived payload integrity mismatch")
    return [found[h] for h in hashes]

def read_archived_payload(sha256, archive=ARCHIVE_NAME):
    from .d1 import D1
    return read_archive_records(D1(database_id=resolve_archive(archive)).query, [sha256])[0]["payload"]

def decode_raw(value, archive_reader=None, *, return_reader=None):
    obj = json.loads(value or '{}')
    if not isinstance(obj, dict):
        raise ValueError('Raw listing must be a JSON object')
    if "_radar_return_sha256" in obj:
        from .return_payload import resolve
        return decode_raw(resolve(obj,return_reader))
    if "_radar_raw_ref" in obj:
        ref = obj["_radar_raw_ref"]
        if not isinstance(ref, dict) or ref.get("v") != 1 or not valid_name(ref.get("archive")):
            raise ValueError("Invalid archive pointer")
        sha = ref.get("sha256")
        if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise ValueError("Invalid archive checksum")
        payload = archive_reader(sha) if archive_reader else read_archived_payload(sha, ref["archive"])
        if not isinstance(payload, str) or hashlib.sha256(payload.encode("utf-8")).hexdigest() != sha:
            raise ValueError("Archived payload digest mismatch")
        if "_radar_raw_ref" in json.loads(payload):
            raise ValueError("Nested archive pointer")
        return decode_raw(payload)
    if obj.get('_radar_raw_v') != 1:
        return obj
    raw = gzip.decompress(base64.b64decode(obj['_radar_raw_gzip'], validate=True))
    if hashlib.sha256(raw).hexdigest() != obj['_radar_raw_sha256']:
        raise ValueError('Raw listing checksum mismatch')
    decoded = json.loads(raw)
    if not isinstance(decoded, dict):
        raise ValueError('Restored listing must be a JSON object')
    return decoded
