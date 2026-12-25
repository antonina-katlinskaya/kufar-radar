import unittest
import json, gzip, base64, hashlib
from radar.raw_payload import decode_raw, read_archive_records, encode_archive_block, decode_archive_block, store_packed_records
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


class ArchiveBlockCodecTests(unittest.TestCase):
    def test_deterministic_lossless_block_and_corruption(self):
        rows=[]
        for value in ('{"title":"Квартира","price":100}','{"title":"Дом","price":200}'):
            raw=value.encode("utf-8")
            rows.append({"sha256":hashlib.sha256(raw).hexdigest(),"payload":value,"payload_bytes":len(raw),"created_at":"2026-12-18T00:00:00Z"})
        packed=encode_archive_block(rows)
        self.assertEqual(packed,encode_archive_block(rows))
        self.assertEqual(decode_archive_block(packed),rows)
        bad=list(rows)
        bad[0]=dict(bad[0],payload=bad[0]["payload"]+" ")
        with self.assertRaises(ValueError):
            encode_archive_block(bad)
        corrupt=bytearray(packed)
        corrupt[-1]^=1
        with self.assertRaises(Exception):
            decode_archive_block(bytes(corrupt))
        with self.assertRaises(ValueError):
            encode_archive_block([])


class PackedArchiveWriterTests(unittest.TestCase):
    def setUp(self):
        import sqlite3
        self.db=sqlite3.connect(":memory:")
        self.db.row_factory=sqlite3.Row
        self.db.execute("CREATE TABLE raw_payloads(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL)")
        self.query=lambda sql,params: [dict(r) for r in self.db.execute(sql,params)]
        def batches(statements):
            self.assertLessEqual(len(statements),10)
            with self.db:
                results=[{"meta":{"changes":self.db.execute(item["sql"],item["params"]).rowcount}} for item in statements]
            yield from results
        self.batches=batches
        self.records=[]
        for i in range(13):
            payload=json.dumps({"id":i,"title":"Минск квартира","details":[1,2,3]},ensure_ascii=False,separators=(",",":"))
            raw=payload.encode("utf-8")
            self.records.append({"sha256":hashlib.sha256(raw).hexdigest(),"payload":payload,"payload_bytes":len(raw),"created_at":"2026-12-18T00:00:00Z"})
        legacy=self.records[0]
        self.db.execute("INSERT INTO raw_payloads VALUES (?,?,?,?)",(legacy["sha256"],legacy["payload"],legacy["payload_bytes"],legacy["created_at"]))
        self.db.commit()
    
    def test_interrupted_atomic_block_and_commit_response_loss(self):
        def interrupted(statements):
            self.assertLessEqual(len(statements),10)
            with self.db:
                for item in statements[:2]:
                    self.db.execute(item["sql"],item["params"])
                raise RuntimeError("simulated failure inside batch")
        with self.assertRaises(RuntimeError):
            store_packed_records(self.query,interrupted,self.records[:4])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_payload_blocks").fetchone()[0],0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_payload_lookup").fetchone()[0],0)
        def lost_response(statements):
            list(self.batches(statements))
            raise RuntimeError("simulated response loss after commit")
        with self.assertRaises(RuntimeError):
            store_packed_records(self.query,lost_response,self.records[:4])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_payload_blocks").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_payload_lookup").fetchone()[0],3)
        result=store_packed_records(self.query,self.batches,self.records[:4])
        self.assertEqual(result,{"existing":4,"newly_packed":0,"verified":4})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_payload_blocks").fetchone()[0],1)

    def test_mixed_write_is_lossless_and_idempotent(self):
        first=store_packed_records(self.query,self.batches,self.records)
        self.assertEqual(first,{"existing":1,"newly_packed":12,"verified":13})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_payloads").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_payload_blocks").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_payload_lookup").fetchone()[0],12)
        restored=read_archive_records(self.query,[r["sha256"] for r in self.records])
        self.assertEqual([x["payload"] for x in restored],[x["payload"] for x in self.records])
        second=store_packed_records(self.query,self.batches,self.records)
        self.assertEqual(second,{"existing":13,"newly_packed":0,"verified":13})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_payload_blocks").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM raw_payload_lookup").fetchone()[0],12)

    def test_rejects_duplicate_input_and_existing_hash_mismatch(self):
        with self.assertRaises(ValueError):
            store_packed_records(self.query,self.batches,[self.records[1],self.records[1]])
        store_packed_records(self.query,self.batches,self.records[:2])
        changed=dict(self.records[1],payload=self.records[1]["payload"]+" ")
        with self.assertRaises(ValueError):
            store_packed_records(self.query,self.batches,[changed])


    def test_large_archive_write_limits_bind_parameters_and_retries(self):
        records=[]
        for i in range(105):
            payload=json.dumps({"id": 1000+i, "title": "Минск квартира"})
            raw=payload.encode("utf-8")
            records.append(dict(sha256=hashlib.sha256(raw).hexdigest(),payload=payload,payload_bytes=len(raw),created_at="2026-12-20T00:00:00Z"))
        def bounded_query(sql, params):
            self.assertLessEqual(len(params),80)
            return self.query(sql,params)
        first=store_packed_records(bounded_query,self.batches,records)
        self.assertEqual(first,{"existing":0,"newly_packed":105,"verified":105})
        restored=read_archive_records(bounded_query,[x["sha256"] for x in records])
        self.assertEqual([x["payload"] for x in restored],[x["payload"] for x in records])
        self.assertEqual(store_packed_records(bounded_query,self.batches,records),
                         {"existing":105,"newly_packed":0,"verified":105})


class PackedArchiveSizeTests(unittest.TestCase):
    def test_packed_storage_reduces_sqlite_pages_for_representative_history(self):
        import sqlite3
        records=[]
        for i in range(100):
            payload=json.dumps({"ad_id":100000+i,"category":1010,"title":"Квартира в Минске","description":"Просторная квартира рядом с метро. "*12,"ad_parameters":[{"p":"size","v":"48.6"},{"p":"rooms","v":2}],"update_time":"2026-12-18T00:00:00Z","features":["лифт","балкон","ремонт"]},ensure_ascii=False,separators=(",",":"))
            raw=payload.encode("utf-8")
            records.append({"sha256":hashlib.sha256(raw).hexdigest(),"payload":payload,"payload_bytes":len(raw),"created_at":"2026-12-18T00:00:00Z"})
        legacy=sqlite3.connect(":memory:")
        packed=sqlite3.connect(":memory:")
        for db in (legacy,packed):
            db.execute("PRAGMA page_size=4096")
        legacy.execute("CREATE TABLE raw_payloads(sha256 TEXT PRIMARY KEY,payload TEXT NOT NULL,payload_bytes INTEGER NOT NULL,created_at TEXT NOT NULL) WITHOUT ROWID")
        legacy.executemany("INSERT INTO raw_payloads VALUES(?,?,?,?)",[(r["sha256"],r["payload"],r["payload_bytes"],r["created_at"]) for r in records])
        packed.executescript("CREATE TABLE raw_payload_blocks(id INTEGER PRIMARY KEY,payload BLOB NOT NULL); CREATE TABLE raw_payload_lookup(sha256 TEXT PRIMARY KEY,block_id INTEGER NOT NULL,position INTEGER NOT NULL) WITHOUT ROWID;")
        for offset in range(0,len(records),10):
            group=records[offset:offset+10]
            block_id=offset//10+1
            packed.execute("INSERT INTO raw_payload_blocks VALUES(?,?)",(block_id,encode_archive_block(group)))
            packed.executemany("INSERT INTO raw_payload_lookup VALUES(?,?,?)",[(r["sha256"],block_id,pos) for pos,r in enumerate(group)])
        for db in (legacy,packed):
            db.commit()
            db.execute("VACUUM")
        legacy_bytes=legacy.execute("PRAGMA page_count").fetchone()[0]*legacy.execute("PRAGMA page_size").fetchone()[0]
        packed_bytes=packed.execute("PRAGMA page_count").fetchone()[0]*packed.execute("PRAGMA page_size").fetchone()[0]
        self.assertLess(packed_bytes,legacy_bytes)
        self.assertEqual(packed.execute("SELECT COUNT(*) FROM raw_payload_lookup").fetchone()[0],100)
        self.assertEqual(len(decode_archive_block(packed.execute("SELECT payload FROM raw_payload_blocks WHERE id=1").fetchone()[0])),10)
