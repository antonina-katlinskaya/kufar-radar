"""Restore only inside the isolated GitHub job. Never query Cloudflare."""
import os, gzip, hashlib, sys
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pysqlite3 as sqlite
raw=Path(sys.argv[1]).read_bytes()
assert raw[:4]==b"BIR1"
token=os.environ.pop("CF_D1_API_TOKEN")
key=hashlib.scrypt(token.encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
db=sqlite.connect(sys.argv[2])
db.executescript(dump.decode("utf-8"))
db.commit()
assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
db.close()
print("STAGE25_BACKUP_RESTORED",len(raw),hashlib.sha256(raw).hexdigest())
