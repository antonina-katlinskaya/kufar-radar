import copy
import json
import sqlite3
import unittest

from radar.history_archive import archive_batch, decode_history, decode_history_rows, restore_row, pointer, restore_exact
from radar.radar_raw_storage import pack_text
from radar.raw_payload import read_archive_records

ARCHIVE = "bir-raw-history-01"


class CandidateTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE raw_payloads(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL)")
        self.db.execute("CREATE TABLE kufar_versions(id INTEGER PRIMARY KEY,raw_json TEXT)")
        self.db.execute("CREATE TABLE bir_versions(id INTEGER PRIMARY KEY,raw_json TEXT)")
        self.raw = json.dumps({"currency":"USD","calculator":[{"currency":"USD","price":12345}],
                               "primary_image_id":"фото","category":1050,
                               "data": "".join(str(i) for i in range(4000))}, ensure_ascii=False)
        self.old = pack_text(self.raw)
        self.db.execute("INSERT INTO kufar_versions VALUES(1,?)", (self.old,))
        self.db.execute("INSERT INTO bir_versions VALUES(1,?)", (self.old,))
        self.db.commit()

    def query(self, sql, params):
        return [dict(r) for r in self.db.execute(sql, params)]

    def batches(self, statements):
        with self.db:
            for s in statements:
                self.db.execute(s["sql"], s["params"])
        return []

    def cas(self, table, rid, old, new):
        with self.db:
            return self.db.execute(f"UPDATE {table} SET raw_json=? WHERE id=? AND raw_json=?", (new,rid,old)).rowcount == 1

    def rows(self, table):
        return self.query("SELECT * FROM "+table, [])

    def reader(self, h, archive):
        self.assertEqual(archive, ARCHIVE)
        return read_archive_records(self.query, [h])[0]["payload"]

    def offload(self, table="kufar_versions", backup=copy.deepcopy, cas=None):
        return archive_batch(table,self.rows(table),ARCHIVE,self.query,self.batches,backup,cas or self.cas)

    def test_roundtrip_and_cross_table_dedup(self):
        for table in ("kufar_versions","bir_versions"):
            self.assertEqual(self.offload(table)["archived"],1)
            row=self.rows(table)[0]
            self.assertEqual(decode_history(row["raw_json"],self.reader),self.raw)
            self.assertEqual(json.loads(row["raw_json"])["category"],1050)
            self.assertEqual(self.offload(table)["archived"],0)
            self.assertTrue(restore_row(table,row,self.reader,self.cas))
            self.assertEqual(self.rows(table)[0]["raw_json"],self.old)
        self.assertEqual(self.query("SELECT COUNT(*) n FROM raw_payload_lookup",[])[0]["n"],1)

    def test_bad_backup_no_source_change(self):
        with self.assertRaises(ValueError):
            self.offload(backup=lambda e: [])
        self.assertEqual(self.rows("kufar_versions")[0]["raw_json"],self.old)
        self.assertEqual(self.offload()["archived"],1)

    def test_bad_archive_and_projection_fail_closed(self):
        p=pointer(self.old,ARCHIVE)
        with self.assertRaises(ValueError):
            restore_exact(p,lambda h,a: "bad")
        self.offload()
        obj=json.loads(p);obj["category"]=999
        with self.assertRaises(ValueError):
            restore_exact(json.dumps(obj),self.reader)

    def test_conflict_does_not_overwrite(self):
        self.assertEqual(self.offload(cas=lambda *a: False)["conflicts"],1)
        self.assertEqual(self.rows("kufar_versions")[0]["raw_json"],self.old)
        self.assertEqual(self.offload()["archived"],1)

    def test_batched_reader_and_aliases(self):
        self.offload()
        p=self.rows("kufar_versions")[0]["raw_json"]
        calls=[]
        def loader(archive, hashes):
            calls.append((archive,hashes))
            return read_archive_records(self.query,hashes)
        rows=[{"raw_json":p,"bir_raw_json":p},{"kufar_raw_json":p}]
        self.assertEqual(decode_history_rows(rows,loader),
                         [{"raw_json":self.raw,"bir_raw_json":self.raw},{"kufar_raw_json":self.raw}])
        self.assertEqual(len(calls),1)
        self.assertEqual(len(calls[0][1]),1)
        with self.assertRaises(ValueError):
            decode_history_rows([{"raw_json":p}],lambda a,h: [])

    def test_plain_and_compressed_read_unchanged(self):
        self.assertEqual(decode_history(self.raw),self.raw)
        self.assertEqual(decode_history(self.old),self.raw)
        self.assertIsNone(decode_history(None))


if __name__ == "__main__":
    unittest.main()
