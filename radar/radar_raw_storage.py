"""Byte-exact gzip storage for the Kufar/Bir violations database only."""
import base64
import gzip
import hashlib
import json

RADAR_DATABASE = "43422bcb-fce7-4ddc-adc7-e9bf457f2837"
PREFIX = '{"_radar_raw_v":1,'

def unpack_text(value):
    if not isinstance(value,str) or not value.startswith(PREFIX):
        return value
    obj=json.loads(value)
    raw=gzip.decompress(base64.b64decode(obj["_radar_raw_gzip"],validate=True))
    if hashlib.sha256(raw).hexdigest()!=obj["_radar_raw_sha256"]:
        raise ValueError("Radar raw checksum mismatch")
    return raw.decode("utf-8")

def pack_text(value):
    if not isinstance(value,str) or len(value)<512:
        return value
    if value.startswith(PREFIX):
        unpack_text(value)  # Already stored; fail on a corrupt envelope.
        return value
    obj=json.loads(value)
    if not isinstance(obj,dict):
        return value
    raw=value.encode("utf-8")
    envelope={"_radar_raw_v":1,
              "_radar_raw_gzip":base64.b64encode(gzip.compress(raw,compresslevel=6,mtime=0)).decode("ascii"),
              "_radar_raw_sha256":hashlib.sha256(raw).hexdigest()}
    # SQL category filters must keep exactly their old semantics.
    for key in ("category","cat","category_id"):
        if key in obj:envelope[key]=obj[key]
    packed=json.dumps(envelope,ensure_ascii=False,separators=(",",":"))
    if len(packed.encode("utf-8"))>=len(raw):
        return value
    if unpack_text(packed)!=value:
        raise ValueError("Radar raw lossless check failed")
    return packed
