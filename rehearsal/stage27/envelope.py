"""Independent recovery envelope: standard Fernet + RSA-OAEP-SHA256.
No Cloudflare credential is accepted by the new encrypt/decrypt functions.
Only public RSA moduli are committed; Windows private keys stay on devices.
"""
import base64, hashlib, json, os, struct, gzip
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC=b"KRB2"
def sha(blob):return hashlib.sha256(blob).hexdigest()
def b64(blob):return base64.b64encode(blob).decode("ascii")
def unb64(s):return base64.b64decode(s,validate=True)
def integer(s):return int.from_bytes(unb64(s),"big")
def oaep():return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),algorithm=hashes.SHA256(),label=None)
def public_key(item):
    key=rsa.RSAPublicNumbers(integer(item["e"]),integer(item["n"])).public_key()
    if key.key_size<3072:raise ValueError("Weak recovery key")
    return key
def canonical(obj):return json.dumps(obj,sort_keys=True,separators=(",",":"),ensure_ascii=True).encode("ascii")
def unpack(blob):
    if len(blob)<8 or blob[:4]!=MAGIC:raise ValueError("Invalid recovery envelope")
    n=struct.unpack(">I",blob[4:8])[0]
    if not 0<n<=65536 or len(blob)<=8+n:raise ValueError("Invalid envelope header length")
    h=blob[8:8+n]
    meta=json.loads(h)
    if canonical(meta)!=h or meta["v"]!=2:raise ValueError("Noncanonical header")
    return meta,h,blob[8+n:]
def open_with_key(blob,key):
    meta,h,token=unpack(blob)
    plain=Fernet(base64.urlsafe_b64encode(key)).decrypt(base64.urlsafe_b64encode(token))
    if plain[:32]!=hashlib.sha256(h).digest():raise ValueError("Unauthenticated header")
    payload=plain[32:]
    if len(payload)!=meta["compressed_bytes"] or sha(payload)!=meta["compressed_sha256"]:raise ValueError("Payload digest mismatch")
    return meta,payload
def seal(payload,metadata,recipients):
    if not recipients or len({x["id"] for x in recipients})!=len(recipients):raise ValueError("Invalid recipients")
    key=os.urandom(32)
    meta={**metadata,"v":2,"algorithm":"RSA-OAEP-SHA256+Fernet","compressed_bytes":len(payload),"compressed_sha256":sha(payload),
          "recipients":[{"id":x["id"],"wrapped":b64(public_key(x).encrypt(key,oaep()))} for x in recipients]}
    h=canonical(meta)
    token=base64.urlsafe_b64decode(Fernet(base64.urlsafe_b64encode(key)).encrypt(hashlib.sha256(h).digest()+payload))
    out=MAGIC+struct.pack(">I",len(h))+h+token
    assert open_with_key(out,key)==(meta,payload)
    return out,meta
def recover(blob,private_key):
    meta,_,_=unpack(blob)
    for r in meta["recipients"]:
        try:key=private_key.decrypt(unb64(r["wrapped"]),oaep())
        except ValueError:continue
        return open_with_key(blob,key)
    raise ValueError("No matching recovery key")
def legacy_decrypt(blob,token):
    magic=blob[:4]
    aad={b"BIR1":b"bir-backup-v1",b"BIP1":b"bir-payload-packet-v1"}.get(magic)
    if aad is None:raise ValueError("Unknown legacy envelope")
    key=hashlib.scrypt(token.encode(),salt=blob[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    payload=AESGCM(key).decrypt(blob[20:32],blob[32:],aad)
    return ("history-sql" if magic==b"BIR1" else "payload-packet"),payload
def selftest():
    from cryptography.fernet import InvalidToken
    key1=rsa.generate_private_key(public_exponent=65537,key_size=3072)
    key2=rsa.generate_private_key(public_exponent=65537,key_size=3072)
    wrong=rsa.generate_private_key(public_exponent=65537,key_size=3072)
    def recipient(k,i):
        p=k.public_key().public_numbers()
        return dict(id=i,n=b64(p.n.to_bytes((p.n.bit_length()+7)//8,"big")),e=b64(p.e.to_bytes(3,"big")))
    rec=[recipient(key1,"one"),recipient(key2,"two")]
    data=gzip.compress(b"independent recovery test")
    blob,meta=seal(data,{"kind":"test","name":"fixture"},rec)
    assert recover(blob,key1)==(meta,data) and recover(blob,key2)==(meta,data)
    try:recover(blob,wrong)
    except ValueError:pass
    else:raise AssertionError("Unrelated key accepted")
    tampered=blob[:-20]+bytes([blob[-20]^1])+blob[-19:]
    try:recover(tampered,key1)
    except (ValueError,InvalidToken):pass
    else:raise AssertionError("Ciphertext tampering accepted")
    m,h,t=unpack(blob)
    m["kind"]="evil"
    h2=canonical(m);tampered=MAGIC+struct.pack(">I",len(h2))+h2+t
    try:recover(tampered,key1)
    except (ValueError,InvalidToken):pass
    else:raise AssertionError("Header tampering accepted")
    print("STAGE27_CRYPTO_SELFTEST two_recipients=true wrong_key_rejected=true ciphertext_tamper_rejected=true header_tamper_rejected=true")
if __name__=="__main__":selftest()
