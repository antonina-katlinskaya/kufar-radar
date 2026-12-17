import unittest
import json, gzip, base64, hashlib
from radar.raw_payload import decode_raw, read_archive_records
from notifications.price_alerts import contact, listing_date
from radar.years import kufar_year

class RawPayloadTests(unittest.TestCase):
    def test_exact_restore_and_alert_parity(self):
        obj={'category':1010,'ad_parameters':[{'p':'year_built','v':2027},{'p':'size','v':'42.5'}],
             'account_parameters':[{'p':'contact_person','v':'Имя'}],
             'update_time':'2026-12-09T15:00:00Z','title':'Квартира','nested':{'a':[1,2,None]}}
        raw=json.dumps(obj,ensure_ascii=False,separators=(',',':'))
        b=raw.encode()
        env=json.dumps({'_radar_raw_v':1,'_radar_raw_gzip':base64.b64encode(gzip.compress(b)).decode(),
                        '_radar_raw_sha256':hashlib.sha256(b).hexdigest(),
                        'category':1010,'ad_parameters':[obj['ad_parameters'][0]]})
        self.assertEqual(decode_raw(raw),decode_raw(env))
        self.assertEqual(contact(raw,'fallback'),contact(env,'fallback'))
        self.assertEqual(listing_date(raw,'2026-12-09T12:00:00Z'),listing_date(env,'2026-12-09T12:00:00Z'))
        self.assertEqual(kufar_year(decode_raw(raw)),kufar_year(decode_raw(env)))
        corrupt=json.loads(env);corrupt['_radar_raw_sha256']='0'*64
        with self.assertRaises(ValueError):decode_raw(json.dumps(corrupt))

    def test_archive_reference_restores_exact_payload_and_rejects_mismatch(self):
        raw=json.dumps({'category':1010,'ad_parameters':[{'p':'year_built','v':2027}],'nested':{'data':[1,2,3]}},ensure_ascii=False)
        sha=hashlib.sha256(raw.encode()).hexdigest()
        ref=json.dumps({'_radar_raw_ref':{'v':1,'archive':'bir-raw-history-01','sha256':sha},'category':1010,'ad_parameters':[{'p':'year_built','v':2027}]})
        self.assertEqual(decode_raw(ref,lambda _:raw),decode_raw(raw))
        with self.assertRaises(ValueError):decode_raw(ref,lambda _:raw+' ')
        bad=json.loads(ref);bad['_radar_raw_ref']['archive']='unknown'
        with self.assertRaises(ValueError):decode_raw(json.dumps(bad),lambda _:raw)


class PackedArchiveTests(unittest.TestCase):
    def test_mixed_archive_and_corruption(self):
        import sqlite3
        from radar.raw_payload import read_archive_records
        db=sqlite3.connect(":memory:")
        db.row_factory=sqlite3.Row
        db.executescript("CREATE TABLE raw_payloads(sha256 TEXT PRIMARY KEY,payload TEXT,payload_bytes INTEGER); CREATE TABLE raw_payload_blocks(id INTEGER PRIMARY KEY,payload BLOB); CREATE TABLE raw_payload_lookup(sha256 TEXT PRIMARY KEY,block_id INTEGER,position INTEGER);")
        def query(sql,params):
            return [dict(r) for r in db.execute(sql,params)]
        def record(value):
            return dict(sha256=hashlib.sha256(value.encode()).hexdigest(),payload=value,payload_bytes=len(value.encode()))
        a,b,c=map(record,('{"a":1}','{"b":2}','{"c":3}'))
        db.execute("INSERT INTO raw_payloads VALUES (?,?,?)",tuple(a.values()))
        db.execute("INSERT INTO raw_payload_blocks VALUES (1,?)",(gzip.compress(json.dumps([b,c]).encode()),))
        db.executemany("INSERT INTO raw_payload_lookup VALUES (?,1,?)",[(b["sha256"],0),(c["sha256"],1)])
        self.assertEqual(read_archive_records(query,[a["sha256"],b["sha256"],c["sha256"]]),[a,b,c])
        with self.assertRaises(ValueError):
            read_archive_records(query,["0"*64])
        db.execute("UPDATE raw_payload_lookup SET position=1 WHERE sha256=?",(b["sha256"],))
        with self.assertRaises(ValueError):
            read_archive_records(query,[b["sha256"]])
