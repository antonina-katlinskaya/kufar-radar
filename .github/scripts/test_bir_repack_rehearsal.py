import sqlite3
import unittest
from bir_repack_schema import setup_sql, switch_sql, rollback_sql, OLD
from bir_repack_rehearsal import SOURCE, TARGET, STATE, copy_batch, compare

class Local:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
    def query(self, sql, params=()):
        with self.conn:
            return [dict(r) for r in self.conn.execute(sql, params)]
    def batch(self, sql):
        self.conn.executescript("BEGIN;"+sql+"COMMIT;")

class RepackTest(unittest.TestCase):
    def setUp(self):
        self.db = Local()
        self.db.batch(setup_sql())
        # Seed before forward sync would normally be installed.
        self.db.query(f"INSERT INTO {SOURCE}(ad_id,profile_id,observed_at,raw_json,first_seen,last_seen,price_byn) VALUES('001','p','t','raw','t','t',190000)")
        self.db.query(f"DELETE FROM {TARGET}")
    def test_lifecycle(self):
        self.assertTrue(copy_batch(self.db))
        self.assertFalse(copy_batch(self.db))
        self.db.query(f"UPDATE {SOURCE} SET raw_json='changed' WHERE ad_id='001'")
        self.assertEqual(compare(self.db)["missing"],0)
        self.db.batch(switch_sql())
        self.db.query(f"UPDATE {SOURCE} SET raw_json='after' WHERE ad_id='001'")
        self.db.query(f"UPDATE {SOURCE} SET price_byn=200000 WHERE ad_id='001'")
        self.db.batch(rollback_sql())
        self.assertEqual(self.db.query(f"SELECT raw_json,price_byn FROM {SOURCE}"),[{"raw_json":"after","price_byn":190000.0}])
    def test_guard(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.batch(switch_sql())
        self.db.conn.rollback()
        self.assertEqual(self.db.query(f"SELECT count(*) n FROM {SOURCE}")[0]["n"],1)
        self.assertEqual(self.db.query(f"SELECT count(*) n FROM {TARGET}")[0]["n"],0)

if __name__ == "__main__":
    unittest.main()
