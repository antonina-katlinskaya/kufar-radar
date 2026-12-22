import json
import sqlite3
import unittest
from radar.radar_raw_storage import pack_text, unpack_text, PREFIX

class RawStorageTests(unittest.TestCase):
    def test_exact_original_and_sql_projection(self):
        raw=json.dumps({"category":1050,"title":"Минск "*1000,"list_time":"2026-12-22","paid_services":{"vip":True},"calculator":[{"currency":"BYN","price":123456}],"ad_parameters":[{"p":"year_built","v":2024}]},ensure_ascii=False,indent=2)
        packed=pack_text(raw)
        self.assertTrue(packed.startswith(PREFIX))
        self.assertLess(len(packed.encode()),len(raw.encode())//2)
        self.assertEqual(unpack_text(packed),raw)
        self.assertEqual(pack_text(packed),packed)
        with sqlite3.connect(":memory:") as db:
            self.assertEqual(db.execute("SELECT json_extract(?, '$.category')",(raw,)).fetchone(),db.execute("SELECT json_extract(?, '$.category')",(packed,)).fetchone())
        envelope=json.loads(packed)
        envelope["_radar_raw_sha256"]="0"*64
        with self.assertRaises(ValueError):unpack_text(json.dumps(envelope,separators=(",",":")))
    def test_legacy(self):
        for value in (None,"","{}",'{"title":"short"}'):
            self.assertEqual(unpack_text(value),value)
            self.assertEqual(pack_text(value),value)

if __name__=="__main__":unittest.main()
