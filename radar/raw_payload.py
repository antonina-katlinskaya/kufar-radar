"""Lossless versioned raw Kufar payload decoding; legacy JSON remains valid."""
import base64
import gzip
import hashlib
import json

ARCHIVE_DB_ID = "fdb1168b-6b59-4c78-8986-8b1b68c36929"
ARCHIVE_NAME = "bir-raw-history-01"

def read_archived_payload(sha256):
    from .d1 import D1
    rows = D1(database_id=ARCHIVE_DB_ID).query(
        "SELECT payload,payload_bytes FROM raw_payloads WHERE sha256=?", [sha256])
    if len(rows) != 1:
        raise ValueError("Archived raw payload missing")
    payload = rows[0]["payload"]
    if len(payload.encode("utf-8")) != rows[0]["payload_bytes"]:
        raise ValueError("Archived payload length mismatch")
    return payload

def decode_raw(value, archive_reader=None):
    obj = json.loads(value or '{}')
    if not isinstance(obj, dict):
        raise ValueError('Raw listing must be a JSON object')
    if "_radar_raw_ref" in obj:
        ref = obj["_radar_raw_ref"]
        if not isinstance(ref, dict) or ref.get("v") != 1 or ref.get("archive") != ARCHIVE_NAME:
            raise ValueError("Invalid archive pointer")
        sha = ref.get("sha256")
        if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise ValueError("Invalid archive checksum")
        payload = (archive_reader or read_archived_payload)(sha)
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
