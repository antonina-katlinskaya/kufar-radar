import hashlib
import json
import sqlite3
import unittest
from radar.backup_payloads import payload_report, verify_payloads
from radar.radar_raw_storage import pack_text

class BackupPayloadTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
           CREATE TABLE kufar_ads (ad_id TEXT, active INTEGER, raw_json TEXT);
           CREATE TABLE kufar_versions (id INTEGER PRIMARY KEY, ad_id TEXT, raw_json TEXT);
           CREATE TABLE bir_objects (raw_json TEXT);
           CREATE TABLE bir_versions (raw_json TEXT);
        """)
        self.raw = json.dumps({"category":7,"body":"z"*1000})
        self.packed = pack_text(self.raw)
        self.ref = json.dumps({"_radar_ref_v":1,"version_id":1,
            "sha256":hashlib.sha256(self.packed.encode()).hexdigest(),"category":7},
            separators=(",",":"))
        self.db.execute("INSERT INTO kufar_versions VALUES(1,'a',?)", (self.packed,))
        self.db.execute("INSERT INTO kufar_ads VALUES('a',0,?)", (self.ref,))
        self.db.execute("INSERT INTO kufar_ads VALUES('b',1,?)", (self.raw,))
        self.db.execute("INSERT INTO bir_objects VALUES(?)", (self.packed,))
    def tearDown(self):
        self.db.close()
    def test_roundtrip_report(self):
        restored = sqlite3.connect(":memory:")
        restored.executescript("\n".join(self.db.iterdump()))
        self.assertEqual(payload_report(restored), payload_report(self.db))
        report = payload_report(restored)
        self.assertEqual(report["payload_verification"],{"packed_payloads_verified":2,"references_verified":1})
        self.assertEqual(report["tables"]["kufar_ads"]["sample_after"],len(self.ref.encode())+len(self.packed.encode()))
        restored.close()
    def test_legacy(self):
        self.db.execute("UPDATE kufar_ads SET raw_json=? WHERE ad_id='a'",(self.raw,))
        self.assertEqual(verify_payloads(self.db)["references_verified"],0)
    def test_invalid_references(self):
        for sql,params in [
            ("DELETE FROM kufar_versions",()),
            ("UPDATE kufar_versions SET ad_id='wrong'",()),
            ("UPDATE kufar_versions SET raw_json=?", (self.raw,)),
            ("UPDATE kufar_versions SET raw_json=?", (self.ref,)),
            ("UPDATE kufar_ads SET active=1 WHERE ad_id='a'",()),
            ("INSERT INTO bir_versions VALUES(?)",(self.ref,)),
            ("UPDATE kufar_ads SET raw_json=? WHERE ad_id='a'",(self.ref.replace('"category":7','"category":8'),)),
        ]:
            with self.subTest(sql=sql):
                self.db.execute("SAVEPOINT case1")
                self.db.execute(sql,params)
                with self.assertRaises(ValueError): verify_payloads(self.db)
                self.db.execute("ROLLBACK TO case1")
                self.db.execute("RELEASE case1")
    def test_corrupt_packed(self):
        self.db.execute("UPDATE bir_objects SET raw_json=?", (self.packed.replace('"category":7','"category":8').replace('"_radar_raw_sha256":"','"_radar_raw_sha256":"0'),))
        with self.assertRaises(ValueError): verify_payloads(self.db)
