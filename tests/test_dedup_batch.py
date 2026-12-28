import hashlib,json,sqlite3,unittest,tempfile,subprocess,sys,os
from radar.dedup_batch import run_batch, storage_stats

class DedupBatchTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.db.executescript("""
        CREATE TABLE kufar_ads(ad_id TEXT, active INTEGER, raw_json TEXT);
        CREATE TABLE kufar_versions(id INTEGER PRIMARY KEY, ad_id TEXT, raw_json TEXT);
        """)
        self.raw=json.dumps({"category":3,"body":"x"*2000})
        self.items=[]
        for i in range(1,4):
            owner=str(i); digest=hashlib.sha256(self.raw.encode()).hexdigest()
            ptr=json.dumps({"_radar_ref_v":1,"version_id":i,"sha256":digest,"category":3},separators=(",",":"))
            self.db.execute("INSERT INTO kufar_ads VALUES (?,0,?)",(owner,self.raw))
            self.db.execute("INSERT INTO kufar_versions VALUES (?,?,?)",(i,owner,self.raw))
            self.items.append((i,owner,i,digest,ptr))
        self.db.commit()
    def tearDown(self): self.db.close()
    def snapshot(self): return self.db.execute("SELECT * FROM kufar_ads ORDER BY rowid").fetchall()
    def test_forward_reverse_idempotent(self):
        before=self.snapshot()
        self.assertEqual(run_batch(self.db,self.items),3)
        self.assertEqual(run_batch(self.db,self.items),0)
        self.assertEqual(run_batch(self.db,self.items,reverse=True),3)
        self.assertEqual(run_batch(self.db,self.items,reverse=True),0)
        self.assertEqual(self.snapshot(),before)
    def test_failed_forward_and_reverse_atomic(self):
        before=self.snapshot()
        with self.assertRaisesRegex(RuntimeError,"Injected"): run_batch(self.db,self.items,inject_failure_after=2)
        self.assertEqual(self.snapshot(),before)
        run_batch(self.db,self.items)
        after=self.snapshot()
        with self.assertRaisesRegex(RuntimeError,"Injected"): run_batch(self.db,self.items,reverse=True,inject_failure_after=2)
        self.assertEqual(self.snapshot(),after)
        self.assertEqual(run_batch(self.db,self.items,reverse=True),3)
    def test_concurrent_changes_not_overwritten(self):
        for sql in ("UPDATE kufar_ads SET active=1 WHERE ad_id='2'",
                    "UPDATE kufar_ads SET raw_json='new' WHERE ad_id='2'",
                    "DELETE FROM kufar_versions WHERE id=2",
                    "INSERT INTO kufar_versions SELECT 22,ad_id,raw_json FROM kufar_versions WHERE id=2"):
            with self.subTest(sql=sql):
                self.db.execute("BEGIN")
                self.db.execute(sql); self.db.commit()
                before=self.snapshot()
                with self.assertRaises(ValueError): run_batch(self.db,self.items)
                self.assertEqual(self.snapshot(),before)
                self.db.execute("UPDATE kufar_ads SET active=0,raw_json=?",(self.raw,))
                self.db.execute("DELETE FROM kufar_versions WHERE id=22")
                self.db.execute("INSERT OR REPLACE INTO kufar_versions VALUES(2,'2',?)",(self.raw,))
                self.db.commit()
    def test_rollback_conflict(self):
        run_batch(self.db,self.items)
        self.db.execute("UPDATE kufar_ads SET active=1,raw_json='new' WHERE ad_id='2'"); self.db.commit()
        before=self.snapshot()
        with self.assertRaises(ValueError): run_batch(self.db,self.items,reverse=True)
        self.assertEqual(self.snapshot(),before)
    def test_process_interruption(self):
        with tempfile.TemporaryDirectory() as d:
            path=os.path.join(d,"crash.sqlite")
            with sqlite3.connect(path) as filedb: self.db.backup(filedb)
            proc=subprocess.run([sys.executable,"-c",
                "import sqlite3,os,sys; from radar.dedup_batch import atomic; db=sqlite3.connect(sys.argv[1]); "
                "exec(\"with atomic(db):\\n db.execute('UPDATE kufar_ads SET raw_json=0 WHERE rowid=1')\\n os._exit(77)\")",
                path])
            self.assertEqual(proc.returncode,77)
            with sqlite3.connect(path) as filedb:
                self.assertEqual(filedb.execute("SELECT * FROM kufar_ads ORDER BY rowid").fetchall(),self.snapshot())
                self.assertEqual(run_batch(filedb,self.items),3)
                self.assertEqual(run_batch(filedb,self.items,reverse=True),3)
    def test_batch_bounds(self):
        for items in ([],[self.items[0]]*201,[self.items[0]]*2):
            with self.assertRaises(ValueError):run_batch(self.db,items)
        self.assertGreater(storage_stats(self.db)["allocated_bytes"],0)

if __name__ == "__main__": unittest.main()
