import hashlib,json,sqlite3,unittest
from radar.d1_dedup import D1Dedup,QuotaGuard,utc_day,UPDATE,encode_plan,partition,MAX_BYTES
from radar.radar_raw_storage import RADAR_DATABASE

class LocalD1:
    database_id=RADAR_DATABASE
    def __init__(self,db): self.db=db;self.calls=0;self.fail_after=False
    def _post(self,body):
        self.calls+=1
        cur=self.db.execute(body["sql"],body["params"])
        rows=[dict(zip([x[0] for x in cur.description],r)) for r in cur.fetchall()]
        self.db.commit()
        if self.fail_after: raise TimeoutError("unknown outcome")
        return [{"success":True,"results":rows,"meta":{"rows_read":len(rows)+5,"rows_written":len(rows) if "UPDATE kufar_ads" in body["sql"] else 0}}]

class D1AdapterTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.db.executescript("""
        CREATE TABLE kufar_ads(ad_id TEXT PRIMARY KEY, active INTEGER, raw_json TEXT);
        CREATE TABLE kufar_versions(id INTEGER PRIMARY KEY, ad_id TEXT, raw_json TEXT);
        CREATE INDEX ix_v ON kufar_versions(ad_id,id);
        CREATE INDEX idx_kufar_ads_active_adid ON kufar_ads(active,ad_id);
        """)
        self.raw=json.dumps({"category":3,"body":"x"*2000})
        self.items=[]
        for i in range(1,4):
            owner=str(i);digest=hashlib.sha256(self.raw.encode()).hexdigest()
            ptr=json.dumps({"_radar_ref_v":1,"version_id":i,"sha256":digest,"category":3},separators=(",",":"))
            self.db.execute("INSERT INTO kufar_ads VALUES (?,0,?)",(owner,self.raw))
            self.db.execute("INSERT INTO kufar_versions VALUES (?,?,?)",(i,owner,self.raw))
            self.items.append((owner,i,self.raw,ptr))
        self.db.commit();self.transport=LocalD1(self.db)
        self.guard=QuotaGuard(lambda:(utc_day(),1_000_000,20_000))
        self.adapter=D1Dedup(self.transport,self.guard)
    def tearDown(self):self.db.close()
    def data(self):return self.db.execute("SELECT raw_json FROM kufar_ads ORDER BY ad_id").fetchall()
    def test_partition_bound(self):
        items=[]
        for i in range(201):
            owner,vid,raw,ptr=self.items[0]
            items.append((str(i),vid,raw,ptr))
        groups=list(partition(items))
        self.assertEqual(sum(map(len,groups)),201)
        self.assertTrue(all(len(encode_plan(g)[0].encode())<=MAX_BYTES and len(g)<=200 for g in groups))
    def test_update_uses_bounded_index(self):
        plan=[r[3] for r in self.db.execute("EXPLAIN QUERY PLAN "+UPDATE,[encode_plan(self.items)[0],0,0,0])]
        self.assertTrue(any("SEARCH kufar_ads USING" in p and "ad_id=?" in p for p in plan),plan)
        self.assertFalse(any("SEARCH kufar_ads USING" in p and "ad_id=?" not in p for p in plan),plan)
    def test_roundtrip_and_repeat(self):
        before=self.data()
        self.assertEqual(self.adapter.run(self.items)["changed"],3)
        self.assertEqual(self.adapter.run(self.items)["changed"],0)
        self.assertEqual(self.adapter.run(self.items,reverse=True)["changed"],3)
        self.assertEqual(self.adapter.run(self.items,reverse=True)["changed"],0)
        self.assertEqual(self.data(),before)
    def test_conflict_zero_writes(self):
        for sql in ("UPDATE kufar_ads SET active=1 WHERE ad_id='2'",
                    "UPDATE kufar_ads SET raw_json='changed' WHERE ad_id='2'",
                    "DELETE FROM kufar_versions WHERE id=2",
                    "INSERT INTO kufar_versions SELECT 99,ad_id,raw_json FROM kufar_versions WHERE id=2"):
            with self.subTest(sql=sql):
                self.db.execute(sql);self.db.commit();before=self.data()
                guard=QuotaGuard(lambda:(utc_day(),0,0))
                with self.assertRaises(RuntimeError):D1Dedup(self.transport,guard).run(self.items)
                self.assertEqual(self.data(),before)
                self.db.execute("UPDATE kufar_ads SET active=0,raw_json=?",(self.raw,))
                self.db.execute("DELETE FROM kufar_versions WHERE id=99")
                self.db.execute("INSERT OR REPLACE INTO kufar_versions VALUES(2,'2',?)",(self.raw,));self.db.commit()
    def test_sql_error_atomic(self):
        self.db.executescript("CREATE TRIGGER fail BEFORE UPDATE ON kufar_ads WHEN NEW.ad_id='2' BEGIN SELECT RAISE(ABORT,'injected'); END;")
        before=self.data()
        with self.assertRaises(RuntimeError):self.adapter.run(self.items)
        self.assertEqual(self.data(),before)
    def test_quota_and_missing_analytics(self):
        for snapshot in (lambda:(utc_day(),3_999_999,0),lambda:(utc_day(),0,69_999),
                         lambda:("old",0,0),lambda:(utc_day(),None,0)):
            guard=QuotaGuard(snapshot)
            with self.assertRaises((RuntimeError,ValueError)):D1Dedup(self.transport,guard).run(self.items)
        self.assertEqual(self.transport.calls,0)
    def test_unknown_result_no_retry(self):
        self.transport.fail_after=True
        with self.assertRaises(RuntimeError):self.adapter.run(self.items)
        self.assertTrue(self.guard.stopped)
        with self.assertRaises(RuntimeError):self.adapter.run(self.items)
        self.assertEqual(self.transport.calls,1)
    def test_reverse_conflict_zero_writes(self):
        self.adapter.run(self.items)
        self.db.execute("UPDATE kufar_ads SET active=1 WHERE ad_id='2'");self.db.commit()
        before=self.data()
        with self.assertRaises(RuntimeError):self.adapter.run(self.items,reverse=True)
        self.assertEqual(self.data(),before)
