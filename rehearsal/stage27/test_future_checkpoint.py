import json, tempfile, sqlite3, hashlib
from pathlib import Path
def main():
    # This isolated CLI selftest owns its crypto dependency. Generic pytest
    # collection must not require adding recovery tooling to production dependencies.
    from cryptography.hazmat.primitives.asymmetric import rsa
    from .envelope import b64, sha
    from .future_checkpoint import REQUIRED,write_set,read_set
    key1=rsa.generate_private_key(public_exponent=65537,key_size=3072)
    key2=rsa.generate_private_key(public_exponent=65537,key_size=3072)
    def recipient(k,i):
        p=k.public_key().public_numbers()
        return dict(id=i,n=b64(p.n.to_bytes((p.n.bit_length()+7)//8,"big")),e=b64(p.e.to_bytes(3,"big")))
    recipients=[recipient(key1,"one"),recipient(key2,"two")]
    with tempfile.TemporaryDirectory() as t:
        root=Path(t);paths={}
        payload=json.dumps({"category":"1010","ad_parameters":[]})
        h=sha(payload.encode())
        ref=json.dumps({"category":"1010","ad_parameters":[],"_radar_raw_ref":{"v":1,"archive":"bir-raw-history-01","sha256":h}})
        for role,tables in REQUIRED.items():
            path=root/(role+".sqlite");db=sqlite3.connect(path)
            for name in sorted(tables):
                if name=="kufar_ads_live":
                    db.execute("CREATE TABLE kufar_ads_live(ad_id TEXT PRIMARY KEY,raw_json TEXT NOT NULL)")
                    db.execute("INSERT INTO kufar_ads_live VALUES(?,?)",("fixture-ad",ref))
                elif name=="pending_proposals":
                    db.execute("CREATE TABLE pending_proposals(ad_id TEXT PRIMARY KEY,version TEXT NOT NULL,payload TEXT NOT NULL)")
                    db.execute("INSERT INTO pending_proposals VALUES(?,?,?)",("fixture-ad","2026-12-12T00:00:00Z",'{"fixture":true}'))
                elif name=="proposal_applied_versions":
                    db.execute("CREATE TABLE proposal_applied_versions(ad_id TEXT PRIMARY KEY,version TEXT NOT NULL)")
                    db.execute("INSERT INTO proposal_applied_versions VALUES(?,?)",("fixture-ad","2026-12-11T00:00:00Z"))
                else:
                    db.execute(f"CREATE TABLE {name}(id INTEGER PRIMARY KEY AUTOINCREMENT,value TEXT)")
                    db.execute(f"INSERT INTO {name}(value) VALUES(?)",("fixture",))
                    db.execute(f"INSERT INTO {name}(value) VALUES(?)",("deleted higher sequence",))
                    db.execute(f"DELETE FROM {name} WHERE id=2")
                    db.execute(f"CREATE INDEX idx_{name}_value ON {name}(value)")
            db.commit();db.close();paths[role]=path
        archive=root/"archive.sqlite";db=sqlite3.connect(archive)
        db.execute("CREATE TABLE raw_payloads(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL) WITHOUT ROWID")
        db.execute("INSERT INTO raw_payloads VALUES(?,?,?,?)",(h,payload,len(payload.encode()),"2026-12-12T00:00:00Z"))
        db.commit();db.close();paths["bir-raw-history-01"]=archive
        layout={"cut_id":"fixture-cut","captured_at":"2026-12-12T00:00:00Z","groups":{k:sorted(v) for k,v in REQUIRED.items()},"views":{f"view{i}":"SELECT 1" for i in range(5)}}
        out=root/"sealed";manifest=write_set(paths,layout,recipients,out)
        a=read_set(out,key1,root/"restored1")
        b=read_set(out,key2,root/"restored2")
        assert a==b and a["databases"]==5 and a["state"]=={"pending_proposals":1,"applied_versions":1}
        assert a["reports"]["bir"]["sequences"]["bir_events"]==2
        incomplete={k:v for k,v in paths.items() if k!="shared"}
        try:write_set(incomplete,layout,recipients,root/"missing")
        except ValueError:pass
        else:raise AssertionError("Missing shared database accepted")
        assert not (root/"missing").exists()
        missing_archive={k:v for k,v in paths.items() if k!="bir-raw-history-01"}
        try:write_set(missing_archive,layout,recipients,root/"missing_archive")
        except KeyError:pass
        else:raise AssertionError("Missing referenced archive accepted")
        assert not (root/"missing_archive").exists()
        # Refuse a noncheckpointed sidecar and a tampered encrypted asset.
        side=Path(str(paths["shared"])+"-wal")
        side.write_bytes(b"fixture-uncheckpointed")
        try:write_set(paths,layout,recipients,root/"badwal")
        except ValueError:pass
        else:raise AssertionError("Uncheckpointed input accepted")
        finally:side.unlink()
        asset=out/"shared.krb";old=asset.read_bytes()
        asset.write_bytes(old[:-1]+bytes([old[-1]^1]))
        try:read_set(out,key1,root/"partial")
        except (ValueError,AssertionError):pass
        else:raise AssertionError("Tampered recovery accepted")
        assert not (root/"partial").exists()
        asset.write_bytes(old)
        print("STAGE27_FUTURE_CHECKPOINT "+json.dumps({"databases":a["databases"],"rows":a["rows"],"pending_restored":1,"applied_versions_restored":1,"sequences_preserved":True,"both_private_keys_verified":True,"missing_role_rejected":True,"missing_archive_rejected":True,"uncheckpointed_input_rejected":True,"partial_restore_not_published":True,"production_writes":0},sort_keys=True))
if __name__=="__main__":main()
