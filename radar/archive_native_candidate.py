"""Experimental native archive packet codec. No network or production integration.

Version 2 keeps the exact compressed envelope in the independent packet while
the D1 archive stores the exact original JSON bytes. Existing v1 packets remain
recoverable. The caller must verify the release identifier/asset before reading.
"""
import base64
import gzip
import hashlib
import json
import re
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from .archive_shards import valid_name

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def native_entry(ad_id, observed_at, envelope):
    obj=json.loads(envelope)
    if not isinstance(obj,dict) or obj.get("_radar_raw_v")!=1 or "_radar_raw_ref" in obj:
        raise ValueError("Expected a gzip original")
    original=gzip.decompress(base64.b64decode(obj["_radar_raw_gzip"],validate=True))
    digest=sha(original)
    if digest!=obj["_radar_raw_sha256"]:
        raise ValueError("Original checksum mismatch")
    text=original.decode("utf-8")
    full=json.loads(text)
    if not isinstance(full,dict) or any(k in full for k in ("_radar_raw_ref","_radar_return_sha256","_radar_raw_v")):
        raise ValueError("Invalid native JSON")
    if full.get("category")!=obj.get("category"):
        raise ValueError("Category projection mismatch")
    params=[x for x in (full.get("ad_parameters") or []) if isinstance(x,dict) and x.get("p") in ("category","year_built")]
    if params!=(obj.get("ad_parameters") or []):
        raise ValueError("Parameter projection mismatch")
    for k in ("account_id","account_parameters"):
        if k in obj and obj[k]!=full.get(k):
            raise ValueError("Account projection mismatch")
    projection={k:v for k,v in obj.items() if k not in ("_radar_raw_v","_radar_raw_gzip","_radar_raw_sha256")}
    return {"ad_id":ad_id,"observed_at":observed_at,"sha256":digest,
            "envelope_sha256":sha(envelope.encode("utf-8")),"payload":envelope,
            "projection":projection},text

def open_packet(blob,ref,derive):
    """Verify the independently retrieved encrypted packet and decrypt it."""
    if not isinstance(blob,bytes) or len(blob)<48 or blob[:4]!=b"BIP1":
        raise ValueError("Invalid packet format")
    if ref.get("packet_sha256")!=sha(blob):
        raise ValueError("Packet checksum mismatch")
    body=AESGCM(derive(blob[4:20])).decrypt(blob[20:32],blob[32:],b"bir-payload-packet-v1")
    package=json.loads(gzip.decompress(body))
    if not isinstance(package,dict) or package.get("v") not in (1,2):
        raise ValueError("Unknown packet version")
    if not valid_name(ref.get("archive")) or package.get("archive")!=ref["archive"]:
        raise ValueError("Packet archive mismatch")
    return package

def recover_entry(package,ref,ad_id):
    """Return (archive payload, exact independent packet payload)."""
    if package.get("v") not in (1,2) or package.get("archive")!=ref.get("archive"):
        raise ValueError("Packet identity mismatch")
    if ref.get("v")!=1 or not re.fullmatch(r"[a-f0-9]{64}",str(ref.get("sha256",""))):
        raise ValueError("Invalid archive reference")
    entries=package.get("entries")
    if not isinstance(entries,list):
        raise ValueError("Missing packet entries")
    matches=[e for e in entries if e.get("ad_id")==ad_id]
    if len(matches)!=1:
        raise ValueError("Missing or ambiguous packet entry")
    e=matches[0]
    if e.get("sha256")!=ref["sha256"]:
        raise ValueError("Entry checksum disagrees with reference")
    payload=e["payload"]
    if package["v"]==1:
        if sha(payload.encode("utf-8"))!=ref["sha256"]:
            raise ValueError("Legacy packet payload mismatch")
        return payload,payload
    rebuilt,native=native_entry(ad_id,e.get("observed_at"),payload)
    if rebuilt!=e:
        raise ValueError("Native packet entry mismatch")
    return native,payload
