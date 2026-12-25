import unittest
from test_bir_repack_rehearsal import Local
from bir_repack_controller import execute
from bir_repack_rehearsal import SOURCE,TARGET,STATE

class Adapter(Local):
    def query(self,sql,params=()):
        if ";" in sql:
            try:
                self.batch(sql)
            except Exception:
                self.conn.rollback()
                raise
            return []
        return super().query(sql,params)

class ControllerTest(unittest.TestCase):
    def test_phases(self):
        db=Adapter()
        self.assertEqual(execute(db,"status")["phase"],"empty")
        with self.assertRaises(RuntimeError):
            execute(db,"switch")
        self.assertEqual(execute(db,"setup")["phase"],"copy")
        with self.assertRaises(RuntimeError):
            execute(db,"setup")
        db.query(f"INSERT INTO {SOURCE}(ad_id,profile_id,observed_at,raw_json,first_seen,last_seen) VALUES('001','p','t','raw','t','t')")
        db.query(f"DELETE FROM {TARGET}")
        with self.assertRaises(RuntimeError):
            execute(db,"switch")
        self.assertTrue(execute(db,"copy")["more"])
        db.query(f"UPDATE {STATE} SET cursor=''")
        self.assertTrue(execute(db,"copy")["more"])
        self.assertFalse(execute(db,"copy")["more"])
        self.assertEqual(execute(db,"verify")["missing"],0)
        self.assertEqual(execute(db,"switch")["phase"],"switched")
        db.query(f"UPDATE {SOURCE} SET raw_json='new'")
        self.assertEqual(execute(db,"rollback")["phase"],"copy")
        self.assertEqual(db.query(f"SELECT raw_json FROM {SOURCE}")[0]["raw_json"],"new")
