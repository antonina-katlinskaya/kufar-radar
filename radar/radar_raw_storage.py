"""Byte-exact gzip storage for the Kufar/Bir violations database only."""
import base64
import gzip
import hashlib
import json
import re

RADAR_DATABASE = "43422bcb-fce7-4ddc-adc7-e9bf457f2837"
PREFIX = '{"_radar_raw_v":1,'
REF_PREFIX = '{"_radar_ref_v"'
REF_CATEGORY_KEYS = ('category', 'cat', 'category_id')

def pointer_info(value):
    """Parse canonical versioned reference and reject corrupt markers."""
    if not isinstance(value,str) or not value.startswith(REF_PREFIX):
        return None
    obj=json.loads(value)
    vid=obj.get('version_id')
    digest=obj.get('sha256')
    if (type(obj.get('_radar_ref_v')) is not int or obj['_radar_ref_v']!=1
            or type(vid) is not int or not 1<=vid<=9007199254740991
            or not isinstance(digest,str) or not re.fullmatch(r'[0-9a-f]{64}',digest)
            or set(obj)-{'_radar_ref_v','version_id','sha256',*REF_CATEGORY_KEYS}):
        raise ValueError('Invalid Radar payload reference')
    return obj

def resolve_pointer(ref, stored):
    """Verify stored bytes and projected SQL categories before decoding."""
    if not isinstance(stored,str) or pointer_info(stored) is not None:
        raise ValueError('Missing or chained Radar payload reference')
    if hashlib.sha256(stored.encode('utf-8')).hexdigest()!=ref['sha256']:
        raise ValueError('Radar payload reference checksum mismatch')
    obj=json.loads(stored)
    projection=lambda x:{k:x[k] for k in REF_CATEGORY_KEYS if k in x}
    if not isinstance(obj,dict) or projection(ref)!=projection(obj):
        raise ValueError('Radar payload reference category mismatch')
    return unpack_text(stored)

def unpack_text(value):
    if pointer_info(value) is not None:
        raise ValueError('Radar payload reference requires database resolution')
    if not isinstance(value,str) or not value.startswith(PREFIX):
        return value
    obj=json.loads(value)
    raw=gzip.decompress(base64.b64decode(obj["_radar_raw_gzip"],validate=True))
    if hashlib.sha256(raw).hexdigest()!=obj["_radar_raw_sha256"]:
        raise ValueError("Radar raw checksum mismatch")
    return raw.decode("utf-8")

def pack_text(value):
    if pointer_info(value) is not None:
        raise ValueError('Cannot pack unresolved Radar payload reference')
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
