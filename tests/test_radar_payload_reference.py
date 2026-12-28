import hashlib,json,sqlite3,unittest
from unittest.mock import patch
from radar.d1 import D1
from radar.radar_raw_storage import RADAR_DATABASE,pack_text,unpack_text,pointer_info,resolve_pointer

def raw(i):
    return json.dumps({'category':1050,'cat':'flat','title':'Минск '*300,'n':i},ensure_ascii=False,indent=2)

def reference(stored,vid,**extra):
    data=json.loads(stored)
    obj={'_radar_ref_v':1,'version_id':vid,'sha256':hashlib.sha256(stored.encode()).hexdigest()}
    obj.update({k:data[k] for k in ('category','cat','category_id') if k in data})
    obj.update(extra)
    return json.dumps(obj,ensure_ascii=False,separators=(',',':'))

class LocalD1(D1):
    def __init__(self, dbid=RADAR_DATABASE):
        self.database_id=dbid
        self.calls=[]
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        self.db.executescript('CREATE TABLE kufar_versions(id INTEGER PRIMARY KEY,raw_json TEXT); CREATE TABLE kufar_ads(ad_id INTEGER PRIMARY KEY,active INT,raw_json TEXT);')
    def _post(self, body):
        self.calls.append(body)
        cur=self.db.execute(body['sql'],body.get('params',[]))
        return [{'results':[dict(r) for r in cur.fetchall()]}]
    def insert(self,vid,stored,ptr):
        self.db.execute('INSERT INTO kufar_versions VALUES(?,?)',(vid,stored))
        self.db.execute('INSERT INTO kufar_ads VALUES(?,0,?)',(vid,ptr))
    def close(self):
        self.db.close()

class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.d=LocalD1()
        self.addCleanup(self.d.close)
    def test_mixed_and_aliases_and_sql_projection(self):
        legacy='{"category":1050,"x":1}'
        packed=pack_text(raw(2))
        self.d.insert(1,legacy,legacy)
        self.d.insert(2,packed,packed)
        self.d.insert(3,pack_text(raw(3)),reference(pack_text(raw(3)),3))
        self.d.insert(4,raw(4),reference(raw(4),4))
        rows=self.d.query("SELECT raw_json,raw_json AS kufar_raw_json FROM kufar_ads WHERE json_extract(raw_json,'$.category')=1050 ORDER BY ad_id")
        self.assertEqual([r['raw_json'] for r in rows],[legacy,raw(2),raw(3),raw(4)])
        self.assertEqual([r['kufar_raw_json'] for r in rows],[legacy,raw(2),raw(3),raw(4)])
        self.assertEqual(len(self.d.calls),2)
        self.assertEqual(self.d.calls[1]['params'],[3,4])
    def test_zero_extra_reads_legacy_and_packed(self):
        self.d.insert(1,raw(1),pack_text(raw(1)))
        self.assertEqual(self.d.query('SELECT raw_json FROM kufar_ads')[0]['raw_json'],raw(1))
        self.assertEqual(len(self.d.calls),1)
    def test_batch_limit(self):
        for i in range(1,152):
            val=pack_text(raw(i)); self.d.insert(i,val,reference(val,i))
        rows=self.d.query('SELECT raw_json FROM kufar_ads ORDER BY ad_id')
        self.assertEqual([r['raw_json'] for r in rows],[raw(i) for i in range(1,152)])
        self.assertEqual([len(c['params']) for c in self.d.calls[1:]],[75,75,1])
    def test_missing_target(self):
        self.d.db.execute('INSERT INTO kufar_ads VALUES(1,0,?)',(reference(raw(1),999),))
        with self.assertRaisesRegex(ValueError,'Missing'):self.d.query('SELECT raw_json FROM kufar_ads')
    def test_changed_target_and_category(self):
        stored=pack_text(raw(1)); self.d.insert(1,stored,reference(stored,1))
        self.d.db.execute('UPDATE kufar_versions SET raw_json=? WHERE id=1',(pack_text(raw(2)),))
        with self.assertRaisesRegex(ValueError,'checksum'):self.d.query('SELECT raw_json FROM kufar_ads')
        self.d.db.execute('UPDATE kufar_versions SET raw_json=? WHERE id=1',(stored,))
        self.d.db.execute('UPDATE kufar_ads SET raw_json=?',(reference(stored,1,category=9),))
        with self.assertRaisesRegex(ValueError,'category'):self.d.query('SELECT raw_json FROM kufar_ads')
    def test_nested_and_invalid_refs(self):
        p=reference(raw(1),1)
        with self.assertRaisesRegex(ValueError,'chained'):resolve_pointer(pointer_info(reference(p,2)),p)
        for p in ('{"_radar_ref_v":2,"version_id":1,"sha256":"'+('a'*64)+'"}','{"_radar_ref_v":1,"version_id":true,"sha256":"'+('a'*64)+'"}','{"_radar_ref_v":1,"version_id":1,"sha256":"x"}'):
            with self.assertRaises(ValueError):pointer_info(p)
    def test_unresolved_pointer_cannot_be_written_or_unpacked(self):
        p=reference(raw(1),1)
        with self.assertRaises(ValueError):unpack_text(p)
        with self.assertRaises(ValueError):pack_text(p)
        for flag in ('0','1'):
            with patch.dict('os.environ',{'RADAR_RAW_COMPRESSION':flag}):
                with self.assertRaises(ValueError):self.d.encode_raw(p)
    def test_reappearance_uses_normal_storage_and_no_extra_reads(self):
        stored=pack_text(raw(1));self.d.insert(1,stored,reference(stored,1))
        self.assertEqual(self.d.query('SELECT raw_json FROM kufar_ads WHERE active=0')[0]['raw_json'],raw(1))
        with patch.dict('os.environ',{'RADAR_RAW_COMPRESSION':'1'}):
            encoded=self.d.encode_raw(raw(2))
        self.d.db.execute('UPDATE kufar_ads SET active=1,raw_json=? WHERE ad_id=1',(encoded,))
        self.d.calls.clear()
        self.assertEqual(self.d.query('SELECT raw_json FROM kufar_ads WHERE active=1')[0]['raw_json'],raw(2))
        self.assertEqual(len(self.d.calls),1)
    def test_other_database_unchanged(self):
        d=LocalD1('another-database');self.addCleanup(d.close)
        p=reference(raw(1),1);d.insert(1,raw(1),p)
        self.assertEqual(d.query('SELECT raw_json FROM kufar_ads')[0]['raw_json'],p)
        self.assertEqual(len(d.calls),1)
