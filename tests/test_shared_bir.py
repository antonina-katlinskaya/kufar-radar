import base64
import json
import unittest
from datetime import datetime, timezone, timedelta
from radar.shared_bir import (listing_from_history, snapshot_payload, can_reuse,
                             validate_snapshot, publish_shared_bir, PRICE_SOURCE)

class SharedBirTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime.now(timezone.utc)
        self.checked=self.now.isoformat()
        self.row={'id':'a','house':'24','listing_json':json.dumps({'number':'12','raw_html':
          '<td class="item__price flat" style="color:#007952"><span class="tprice">59 923 €</span></td>'}),
          'detail_json':json.dumps({'Rassrochka10_cena':63000,'cena':65000,'obschPloschad':44.42,'comnat':1,'etaj':5}),
          'detail_fetched_at':self.checked}
        self.item=listing_from_history(self.row)
        self.payload=snapshot_payload([self.item],self.checked,now=self.now)
    def test_table_special_price_wins_over_old_card(self):
        self.assertEqual(self.item.price_fast_eur,59923)
        self.assertEqual(self.item.raw['detail_special_price_eur'],63000)
        self.assertEqual(self.payload['items'][0]['price_fast_eur'],59923)
        self.assertEqual(self.payload['items'][0]['unit_no'],'12')
        self.assertNotIn('raw',self.payload['items'][0])
        self.assertEqual(self.payload['price_source'],PRICE_SOURCE)
    def test_fail_closed_on_unknown_or_duplicate_special_price(self):
        row={**self.row,'listing_json':'{}'}
        with self.assertRaises(RuntimeError):listing_from_history(row)
        with self.assertRaises(RuntimeError):snapshot_payload([self.item,self.item],self.checked)
    def test_reuse_same_verified_version_and_reject_legacy_stale(self):
        self.assertTrue(can_reuse(self.payload,self.checked,now=self.now))
        old={**self.payload};old.pop('price_source')
        self.assertFalse(can_reuse(old,self.checked,now=self.now))
        self.assertFalse(can_reuse(self.payload,self.checked,now=self.now+timedelta(minutes=36)))
    def test_publisher_uses_existing_version_without_write(self):
        calls=[]
        def req(method,path,body=None):
            calls.append(method)
            return {'sha':'old','encoding':'base64','content':base64.b64encode(json.dumps(self.payload).encode()).decode()}
        self.assertEqual(publish_shared_bir([self.item],self.checked,'unit-test',request=req),'reused')
        self.assertEqual(calls,['GET'])
    def test_publisher_upgrades_same_version_using_lease(self):
        old={**self.payload};old.pop('price_source')
        calls=[]
        def req(method,path,body=None):
            calls.append(method)
            if method=='GET':
                return {'sha':'old','encoding':'base64','content':base64.b64encode(json.dumps(old).encode()).decode()}
            self.assertEqual(body['sha'],'old')
            self.assertEqual(body['branch'],'realt-bir-snapshot')
            new=json.loads(base64.b64decode(body['content']))
            self.assertEqual(new['items'],self.payload['items'])
            return {'content':{'sha':'new'}}
        self.assertEqual(publish_shared_bir([self.item],self.checked,'unit-test',request=req),'published')
        self.assertEqual(calls,['GET','PUT'])
    def test_publisher_does_not_overwrite_newer_unverified_version(self):
        old={**self.payload,'checked_at':(self.now+timedelta(seconds=10)).isoformat()}
        old.pop('price_source')
        def req(method,path,body=None):
            self.assertEqual(method,'GET')
            return {'sha':'old','encoding':'base64','content':base64.b64encode(json.dumps(old).encode()).decode()}
        with self.assertRaises(RuntimeError):publish_shared_bir([self.item],self.checked,'unit-test',request=req)

if __name__=='__main__': unittest.main()
