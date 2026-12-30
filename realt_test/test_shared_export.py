import json, os, sqlite3, tempfile, unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
from realt_test import export_bir
from realt_test.shared_bir import PRICE_SOURCE
class SharedExportTests(unittest.TestCase):
    def test_version_fence_prevents_export_of_different_successful_scan(self):
        c=sqlite3.connect(':memory:')
        c.executescript("CREATE TABLE bir_scans(checked_at TEXT,status TEXT);CREATE TABLE bir_objects(id TEXT,house TEXT,listing_json TEXT,detail_json TEXT,detail_fetched_at TEXT,present INT);INSERT INTO bir_objects VALUES('1','x','{}','{}',NULL,1);INSERT INTO bir_scans VALUES('v1','ok');INSERT INTO bir_scans VALUES('v2','ok');")
        self.assertEqual(c.execute(export_bir.SQL,('v1',)).fetchall(),[])
        self.assertEqual(len(c.execute(export_bir.SQL,('v2',)).fetchall()),1)
    def test_existing_verified_version_causes_zero_d1_requests(self):
        checked=datetime.now(timezone.utc).isoformat()
        with tempfile.TemporaryDirectory() as folder:
            file=Path(folder,'meta.json');file.write_text(json.dumps({'ok':True,'checked_at':checked}))
            payload={'schema':1,'complete':True,'checked_at':checked,'price_source':PRICE_SOURCE,
                     'items':[{'object_key':'1','price_fast_eur':59000}]}
            with patch.dict(os.environ,{'BIR_EXPORT_META_PATH':str(file)}), \
                 patch('realt_test.export_bir.GitHubFile') as gh, \
                 patch('realt_test.export_bir.urlopen') as request:
                gh.return_value.read.return_value=payload
                export_bir.main()
                request.assert_not_called()
                gh.return_value.write.assert_not_called()
    def test_old_legacy_version_not_reused(self):
        from realt_test.bir_snapshot import decode
        checked=datetime.now(timezone.utc).isoformat()
        with self.assertRaises(RuntimeError):
            decode({'schema':1,'complete':True,'checked_at':checked,
                    'items':[{'object_key':'1','price_fast_eur':59000}]})
if __name__=='__main__':unittest.main()
