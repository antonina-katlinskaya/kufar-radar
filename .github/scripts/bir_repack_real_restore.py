"""Local restored backup only; no Cloudflare requests."""
import hashlib,gzip,json,os,tempfile
from pathlib import Path
import pysqlite3 as sqlite3
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from bir_repack_bounded_verify import verify_page
from bir_repack_views import preserve_views
from bir_repack_schema import setup_sql,switch_sql,rollback_sql,OLD
from bir_repack_rehearsal import SOURCE,TARGET,STATE,COLS,copy_batch,compare

class Local:
    def __init__(self,db): self.db=db
    def query(self,sql,params=()):
        with self.db:
            return [dict(r) for r in self.db.execute(sql,params)]
    def batch(self,sql):
        try: self.db.executescript("BEGIN;"+sql+"COMMIT;")
        except Exception:
            self.db.rollback()
            raise

def main():
    raw=Path("backup/bir-backup.enc").read_bytes()
    assert raw[:4]==b"BIR1"
    key=hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(),salt=raw[4:20],n=2**17,r=8,p=1,maxmem=256*1024*1024,dklen=32)
    dump=gzip.decompress(AESGCM(key).decrypt(raw[20:32],raw[32:],b"bir-backup-v1"))
    with tempfile.TemporaryDirectory() as tmp:
        db=sqlite3.connect(str(Path(tmp)/"restored.sqlite"))
        db.executescript(dump.decode("utf-8"))
        db.row_factory=sqlite3.Row
        local=Local(db)
        assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        def fingerprint():
            result={}
            for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'repack_v2_%' ORDER BY name"):
                quoted='"'+name.replace('"','""')+'"'
                cols=len(db.execute("PRAGMA table_info("+quoted+")").fetchall())
                h=hashlib.sha256()
                for row in db.execute("SELECT * FROM "+quoted+" ORDER BY "+",".join(str(i+1) for i in range(cols))):
                    h.update(repr(tuple(row)).encode()+b"\n")
                result[name]=h.hexdigest()
            return result
        baseline=fingerprint()
        original_cols=[r[1] for r in db.execute("PRAGMA table_info(kufar_ads_live)")]
        assert original_cols==COLS.split(",")
        local.batch(setup_sql())
        with db:
            db.execute(f"INSERT INTO {SOURCE} ({COLS}) SELECT {COLS} FROM kufar_ads_live")
            db.execute(f"DELETE FROM {TARGET}")
        batches=0
        while copy_batch(local): batches+=1
        cursor=None
        checked=0
        while True:
            page=verify_page(local,cursor)
            checked+=page["checked"]
            if page["done"]: break
            cursor=page["cursor"]
        result=compare(local)
        assert checked==result["source_count"]
        # Verify detection of a mismatch, without committing any altered data.
        db.execute("SAVEPOINT mismatch_test")
        db.execute(f"UPDATE {TARGET} SET raw_json='mismatch' WHERE ad_id=(SELECT min(ad_id) FROM {TARGET})")
        try:
            # Local.query commits, so use a non-committing adapter here.
            class ReadOnly:
                def query(self,sql,params=()):
                    return [dict(r) for r in db.execute(sql,params)]
            try: verify_page(ReadOnly())
            except RuntimeError: pass
            else: raise AssertionError("Mismatch not detected")
        finally:
            db.execute("ROLLBACK TO mismatch_test")
            db.execute("RELEASE mismatch_test")
        assert result["source_count"]==db.execute("SELECT count(*) FROM kufar_ads_live").fetchone()[0]
        local.batch(switch_sql())
        local.batch(rollback_sql())
        assert compare(local)==result
        assert not db.execute(f"SELECT {COLS} FROM kufar_ads_live EXCEPT SELECT {COLS} FROM {SOURCE}").fetchone()
        assert not db.execute(f"SELECT {COLS} FROM {SOURCE} EXCEPT SELECT {COLS} FROM kufar_ads_live").fetchone()
        # Exercise actual table name and dependent views on restored copy only.
        views=[tuple(r) for r in db.execute("SELECT name,sql FROM sqlite_schema WHERE type='view' ORDER BY name")]
        def view_schema():
            return [tuple(r) for r in db.execute("SELECT name,sql FROM sqlite_schema WHERE type='view' ORDER BY name")]
        def view_counts():
            result={}
            for name,_ in views:
                quoted='"'+name.replace('"','""')+'"'
                cols=len(db.execute("PRAGMA table_info("+quoted+")").fetchall())
                hashes=sorted(hashlib.sha256(repr(tuple(row)).encode()).digest() for row in db.execute("SELECT * FROM "+quoted))
                result[name]=(len(hashes),hashlib.sha256(b"".join(hashes)).hexdigest())
            return result
        counts=view_counts()
        # Verify index column definitions and currency trigger on replacement.
        def index_shapes(table):
            return sorted((r[2],tuple(x[2] for x in db.execute("PRAGMA index_info("+chr(34)+r[1]+chr(34)+")"))) for r in db.execute("PRAGMA index_list("+table+")"))
        expected_indexes=index_shapes("kufar_ads_live")
        local.batch(preserve_views(views, "ALTER TABLE kufar_ads_live RENAME TO repack_v2_original; ALTER TABLE "+SOURCE+" RENAME TO kufar_ads_live"))
        assert view_schema()==views and view_counts()==counts
        assert index_shapes("kufar_ads_live")==expected_indexes
        local.batch(preserve_views(views, "ALTER TABLE kufar_ads_live RENAME TO "+SOURCE+"; ALTER TABLE repack_v2_original RENAME TO kufar_ads_live"))
        assert view_schema()==views and view_counts()==counts
        assert fingerprint()==baseline
        assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        print(json.dumps({"verified":True,"rows":result["source_count"],"batches":batches,"protected_tables":len(baseline),"bounded_rows_verified":checked,"mismatch_detection":True,"views_verified":len(views),"view_values_verified":True,"index_shapes_verified":True,"production_writes":0,"backup_sha256":hashlib.sha256(raw).hexdigest()}))
        db.close()
if __name__=="__main__": main()
