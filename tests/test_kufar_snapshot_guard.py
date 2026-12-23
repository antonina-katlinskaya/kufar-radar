import copy
import sqlite3
import unittest
from unittest.mock import patch

from radar.models import KufarListing
from radar.store import InvalidKufarSnapshot, save_kufar, _KUFAR_GUARD_PREFIX

SCHEMA = """
CREATE TABLE state(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE kufar_ads(
 ad_id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, url TEXT, active INTEGER NOT NULL DEFAULT 1,
 first_seen_at TEXT NOT NULL,last_seen_at TEXT NOT NULL, price_eur REAL,price_byn REAL,area REAL,
 rooms INTEGER,floor INTEGER,address TEXT,title TEXT,fingerprint TEXT,raw_json TEXT);
CREATE TABLE kufar_versions(
 id INTEGER PRIMARY KEY,ad_id TEXT,observed_at TEXT,price_eur REAL,price_byn REAL,area REAL,
 rooms INTEGER,floor INTEGER,address TEXT,title TEXT,fingerprint TEXT,raw_json TEXT);
CREATE INDEX idx_kufar_ads_profile_active_adid ON kufar_ads(profile_id,active,ad_id);
"""

class DB:
    supports_kufar_snapshot_guard=True
    def __init__(self):
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.stock_rows_read=0
        self.stock_queries=0
        self.after_stock_read=None
    def query(self,sql,params=None):
        rows=[dict(row) for row in self.conn.execute(sql,params or [])]
        if 'SELECT * FROM kufar_ads' in sql:
            self.stock_rows_read+=len(rows)
            self.stock_queries+=1
            if self.after_stock_read:
                fn,self.after_stock_read=self.after_stock_read,None
                fn()
        return rows
    def execute(self,sql,params=None):
        return self.conn.execute(sql,params or [])
    def batch(self,statements):
        with self.conn:
            for sql,params in statements:
                self.execute(sql,params)
    def get_state(self,key,default=None):
        row=self.conn.execute('SELECT value FROM state WHERE key=?',[key]).fetchone()
        return row['value'] if row else default
    def set_state(self,key,value):
        self.execute("INSERT INTO state VALUES(?,?,'now') ON CONFLICT(key) DO UPDATE SET value=excluded.value",[key,value])
    def reset_metrics(self):
        self.stock_rows_read=self.stock_queries=0

def ads(n=120,profile='p'):
    return [KufarListing(str(i),f'https://example.test/{i}',profile,100000+i,300000+i,45.5,2,3,
                         'address','title',{'list_time':'2026-12-23T00:00:00Z','category':'1010'})
            for i in range(n)]

class KufarSnapshotGuardTest(unittest.TestCase):
    def setUp(self):
        self.db=DB()
        self.items=ads()
        self.clock=patch('radar.store.now',return_value='2026-12-23T03:00:00+00:00')
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.addCleanup(self.db.conn.close)

    def save(self,items=None):
        return save_kufar(self.db,self.items if items is None else items,'p',return_previous_count=True)

    def prime(self):
        self.save()
        self.assertIsNone(self.db.get_state(_KUFAR_GUARD_PREFIX+'p'))
        self.save()
        self.assertTrue(self.db.get_state(_KUFAR_GUARD_PREFIX+'p').startswith('valid:'))
        self.db.reset_metrics()

    def test_exact_repeat_avoids_every_stock_read_and_matches_legacy_return(self):
        self.prime()
        self.assertEqual(self.save(list(reversed(self.items))),([],120))
        self.assertEqual(self.db.stock_queries,0)
        self.assertEqual(self.db.stock_rows_read,0)
        self.db.supports_kufar_snapshot_guard=False
        self.assertEqual(self.save(),([],120))
        self.assertEqual(self.db.stock_rows_read,120)

    def test_source_change_is_not_skipped_and_versions_are_retained(self):
        self.prime()
        altered=copy.deepcopy(self.items)
        altered[0].price_byn+=1000
        changed,count=self.save(altered)
        self.assertEqual([i.ad_id for i in changed],['0'])
        self.assertEqual(count,120)
        self.assertGreaterEqual(self.db.stock_rows_read,120)
        self.assertIsNone(self.db.get_state(_KUFAR_GUARD_PREFIX+'p'))
        self.assertEqual(self.db.query("SELECT COUNT(*) AS n FROM kufar_versions WHERE ad_id='0'")[0]['n'],2)
        self.assertEqual(self.save(altered),([],120))
        self.db.reset_metrics()
        self.assertEqual(self.save(altered),([],120))
        self.assertEqual(self.db.stock_queries,0)

    def test_raw_only_difference_is_checked_not_silently_cached(self):
        self.prime()
        altered=copy.deepcopy(self.items)
        altered[0].raw['paid_services']={'vip':True}
        changed,_=self.save(altered)
        self.assertEqual([i.ad_id for i in changed],['0'])
        self.assertGreaterEqual(self.db.stock_rows_read,120)

    def test_direct_local_mutation_invalidates_and_reconciles(self):
        self.prime()
        self.db.execute("UPDATE kufar_ads SET area=99 WHERE ad_id='0'")
        self.assertIsNone(self.db.get_state(_KUFAR_GUARD_PREFIX+'p'))
        changed,_=self.save()
        self.assertEqual([i.ad_id for i in changed],['0'])
        self.assertEqual(self.db.query("SELECT area FROM kufar_ads WHERE ad_id='0'")[0]['area'],45.5)

    def test_rejection_can_never_become_valid(self):
        self.prime()
        with self.assertRaises(InvalidKufarSnapshot):
            self.save(self.items[:10])
        self.assertFalse((self.db.get_state(_KUFAR_GUARD_PREFIX+'p') or '').startswith('valid:'))
        self.assertEqual(self.db.query('SELECT COUNT(*) AS n FROM kufar_ads WHERE active=1')[0]['n'],120)

    def test_disappearance_and_reappearance_invalidate_and_preserve_records(self):
        self.prime()
        self.assertEqual(self.save(self.items[:-1]),([],120))
        self.assertIsNone(self.db.get_state(_KUFAR_GUARD_PREFIX+'p'))
        self.assertEqual(self.db.query("SELECT active FROM kufar_ads WHERE ad_id='119'")[0]['active'],0)
        self.assertEqual(self.save(),([],119))
        self.assertEqual(self.db.query("SELECT active FROM kufar_ads WHERE ad_id='119'")[0]['active'],1)

    def test_mutation_between_read_and_certificate_cannot_certify(self):
        self.save()
        self.db.after_stock_read=lambda:self.db.execute("UPDATE kufar_ads SET area=99 WHERE ad_id='0'")
        self.save()
        self.assertIsNone(self.db.get_state(_KUFAR_GUARD_PREFIX+'p'))
        changed,_=self.save()
        self.assertEqual([i.ad_id for i in changed],['0'])

    def test_trigger_loss_discards_all_old_certificates_before_reuse(self):
        self.prime()
        self.db.execute('DROP TRIGGER kufar_snapshot_guard_v1_update')
        self.db.execute("UPDATE kufar_ads SET area=99 WHERE ad_id='0'")
        self.db._kufar_guard_ready=None
        changed,_=self.save()
        self.assertEqual([i.ad_id for i in changed],['0'])
        self.assertGreaterEqual(self.db.stock_rows_read,120)

    def test_daily_reconciliation(self):
        self.prime()
        with patch('radar.store.now',return_value='2026-12-24T03:00:00+00:00'):
            self.assertEqual(self.save(),([],120))
        self.assertEqual(self.db.stock_rows_read,120)

    def test_direct_insert_and_delete_invalidate(self):
        self.prime()
        self.db.execute("INSERT INTO kufar_ads(ad_id,profile_id,active,first_seen_at,last_seen_at) VALUES('extra','p',1,'a','a')")
        self.assertIsNone(self.db.get_state(_KUFAR_GUARD_PREFIX+'p'))
        self.save()
        self.save()
        self.assertTrue(self.db.get_state(_KUFAR_GUARD_PREFIX+'p').startswith('valid:'))
        self.db.execute("DELETE FROM kufar_ads WHERE ad_id='0'")
        self.assertIsNone(self.db.get_state(_KUFAR_GUARD_PREFIX+'p'))
        self.assertGreater(self.save()[1],0)

    def test_duplicate_input_falls_back_to_legacy_without_certifying(self):
        self.prime()
        self.assertEqual(self.save(self.items+[self.items[-1]]),([],120))
        self.assertEqual(self.db.stock_rows_read,120)

    def test_schema_failure_falls_back_to_full_reconciliation(self):
        self.db.batch=lambda _: (_ for _ in ()).throw(RuntimeError('DDL unavailable'))
        # Stock is empty; just verify capability failure does not fake a hit.
        self.assertEqual(self.save([]),([],0))
        self.assertGreater(self.db.stock_queries,0)
        self.assertIsNone(self.db.get_state(_KUFAR_GUARD_PREFIX+'p'))

if __name__=='__main__':
    unittest.main()
