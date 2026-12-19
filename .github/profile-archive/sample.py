"""Generate disposable real-snapshot fixture; no raw data in logs or artifacts."""
import sys, os, gzip, json, hashlib, tempfile, base64
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
# In GitHub this file lives .github/profile-archive.
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_profile_model as m
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
raw=Path("backup/bir-backup.enc").read_bytes()
assert raw[:4]==b"BIR1" and b.sha(raw)==b.SOURCE_HASH
key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
with tempfile.TemporaryDirectory() as tmp:
    db=p.sqlite.connect(str(Path(tmp)/"source.sqlite"));db.executescript(dump.decode());del dump
    assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
    m.ref_inventory(db)
    fields,keys,fp,_=p.shape(db,m.TABLE)
    assert fields==["rowid","profile_id","account_id","company","contact_names","profile_url","source","enabled","first_seen","last_seen"]
    predicate=m.cold_predicate(True)+" AND account_id IS NOT NULL AND profile_id=('account:'||account_id)"
    rows=list(db.execute("SELECT "+",".join("p."+p.q(x) for x in fields)+" FROM kufar_profiles p WHERE "+predicate+" ORDER BY p.rowid LIMIT 128"))
    assert len(rows)==128
    payload,digest=m.pack(rows)
    out={"rows":rows,"payload":base64.b64encode(payload).decode(),"sha256":digest}
    Path(sys.argv[1]).write_text(json.dumps(out,separators=(",",":")))
    db.close()
print("ACTUAL_FIXTURE_READY: 128 archived profiles; data not logged")
