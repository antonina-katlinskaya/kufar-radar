"""Lossless versioned raw Kufar payload decoding; legacy JSON remains valid."""
import base64
import gzip
import hashlib
import json

from .archive_shards import FIRST_ID as ARCHIVE_DB_ID, valid_name, resolve_archive
ARCHIVE_NAME = "bir-raw-history-01"

def read_archived_payload(sha256, archive=ARCHIVE_NAME):
    from .d1 import D1
    rows = D1(database_id=resolve_archive(archive)).query(
        "SELECT payload,payload_bytes FROM raw_payloads WHERE sha256=?", [sha256])
    if len(rows) != 1:
        raise ValueError("Archived raw payload missing")
    payload = rows[0]["payload"]
    if len(payload.encode("utf-8")) != rows[0]["payload_bytes"]:
        raise ValueError("Archived payload length mismatch")
    return payload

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
