"""Lossless versioned raw Kufar payload decoding; legacy JSON remains valid."""
import base64
import gzip
import hashlib
import json

def decode_raw(value):
    obj = json.loads(value or '{}')
    if not isinstance(obj, dict):
        raise ValueError('Raw listing must be a JSON object')
    if obj.get('_radar_raw_v') != 1:
        return obj
    raw = gzip.decompress(base64.b64decode(obj['_radar_raw_gzip'], validate=True))
    if hashlib.sha256(raw).hexdigest() != obj['_radar_raw_sha256']:
        raise ValueError('Raw listing checksum mismatch')
    decoded = json.loads(raw)
    if not isinstance(decoded, dict):
        raise ValueError('Restored listing must be a JSON object')
    return decoded
