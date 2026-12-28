import json,sqlite3,unittest
from pathlib import Path

class PinTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.db.executescript("""
        CREATE TABLE kufar_ads(ad_id TEXT PRIMARY KEY,active INTEGER,raw_json TEXT);
        CREATE TABLE kufar_versions(id INTEGER PRIMARY KEY AUTOINCREMENT,ad_id TEXT,raw_json TEXT);
        INSERT INTO kufar_ads VALUES('a',0,'{"_radar_ref_v":1,"version_id":1}'),('b',0,'not-json');
        INSERT INTO kufar_versions VALUES(1,'a','original'),(2,'b','original');
        """)
        self.db.executescript((Path(__file__).resolve().parents[1]/"migrations/radar_reference_pins_20261229.sql").read_text())
    def tearDown(self): self.db.close()
    def test_pin_prohibits_target_changes(self):
        for statement in ("DELETE FROM kufar_versions WHERE id=1",
                          "UPDATE kufar_versions SET raw_json='new' WHERE id=1",
                          "UPDATE kufar_versions SET ad_id='b' WHERE id=1",
                          "UPDATE kufar_versions SET id=3 WHERE id=1",
                          "INSERT OR REPLACE INTO kufar_versions VALUES(1,'b','new')"):
            with self.subTest(statement=statement):
                with self.assertRaises(sqlite3.IntegrityError): self.db.execute(statement)
        self.assertEqual(self.db.execute("SELECT raw_json FROM kufar_versions WHERE id=1").fetchone(),("original",))
    def test_new_and_unreferenced_versions_allowed(self):
        self.db.execute("INSERT INTO kufar_versions(ad_id,raw_json) VALUES('a','new')")
        self.db.execute("UPDATE kufar_versions SET raw_json='new' WHERE id=2")
        self.db.execute("DELETE FROM kufar_versions WHERE id=2")
        self.db.execute("UPDATE kufar_ads SET raw_json='original',active=1 WHERE ad_id='a'")
        self.db.execute("DELETE FROM kufar_versions WHERE id=1")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM kufar_versions").fetchone(),(1,))
    def test_active_pointer_still_pinned(self):
        self.db.execute("UPDATE kufar_ads SET active=1 WHERE ad_id='a'")
        with self.assertRaises(sqlite3.IntegrityError): self.db.execute("DELETE FROM kufar_versions WHERE id=1")
