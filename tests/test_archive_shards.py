import unittest
from unittest.mock import patch
import json,hashlib
from radar.archive_shards import choose_archive,provision,valid_name,FIRST_ID
from radar.raw_payload import decode_raw

def db(name,size=0,id=None):return {"name":name,"uuid":id or name,"file_size":size}
class ArchiveShardTests(unittest.TestCase):
    def test_existing_shard(self):
        self.assertEqual(choose_archive([db("bir-raw-history-01",100,FIRST_ID)],1000),("bir-raw-history-01",FIRST_ID))
    def test_rollover(self):
        self.assertEqual(choose_archive([db("bir-raw-history-01",439_000_000)],1000),("bir-raw-history-02",None))
        self.assertEqual(choose_archive([db("bir-raw-history-01",439_000_000),db("bir-raw-history-02",100)],1000),("bir-raw-history-02","bir-raw-history-02"))
    def test_reserve_and_total(self):
        with self.assertRaises(RuntimeError):choose_archive([db("bir-raw-history-01",440_000_000)]+[db("other"+str(i)) for i in range(8)],0)
        with self.assertRaises(RuntimeError):choose_archive([db("other",4_999_000_000)],0)
    def test_provision_and_retry(self):
        data=[db("bir-raw-history-01",439_000_000)]
        created=[];initialized=[]
        def listing(page):return {"success":True,"result":data,"result_info":{"total_pages":1}}
        def create(name):
            created.append(name);d=db(name);data.append(d)
            return {"success":True,"result":d}
        def describe(id):return next(d for d in data if d["uuid"]==id)
        def initialize(id,sql):initialized.append(id)
        self.assertEqual(provision(listing,create,describe,initialize,1000),("bir-raw-history-02","bir-raw-history-02",True))
        self.assertEqual(provision(listing,create,describe,initialize,1000),("bir-raw-history-02","bir-raw-history-02",False))
        self.assertEqual(created,["bir-raw-history-02"])
        self.assertEqual(len(initialized),2)
    def test_new_and_legacy_pointer(self):
        value='{"category":1010,"title":"exact"}'
        digest=hashlib.sha256(value.encode()).hexdigest()
        for name in ("bir-raw-history-01","bir-raw-history-02"):
            with patch("radar.raw_payload.read_archived_payload",return_value=value) as reader:
                self.assertEqual(decode_raw(json.dumps({"_radar_raw_ref":{"v":1,"archive":name,"sha256":digest}})),json.loads(value))
                reader.assert_called_once_with(digest,name)
        for name in ("other","bir-raw-history-00","bir-raw-history-11"):self.assertFalse(valid_name(name))

    def test_inventory_resolution_uses_same_api_for_old_and_new(self):
        from radar.archive_shards import resolve_archive
        from unittest.mock import MagicMock
        from radar.archive_shards import inventory
        rows=[db("bir-raw-history-01",100,FIRST_ID),db("bir-raw-history-02",200,"second")]
        response=MagicMock()
        response.json.return_value={"success":True,"result":rows,"result_info":{"total_pages":1}}
        resolve_archive.cache_clear()
        try:
            with patch("httpx.Client") as client:
                client.return_value.__enter__.return_value.get.return_value=response
                self.assertEqual(resolve_archive("bir-raw-history-01"),FIRST_ID)
                self.assertEqual(resolve_archive("bir-raw-history-02"),"second")
                self.assertEqual(client.return_value.__enter__.return_value.get.call_count,2)
                with self.assertRaises(RuntimeError):resolve_archive("bir-raw-history-03")
        finally:resolve_archive.cache_clear()
