"""Offline test of numerical diagnostics and nightly budget; no network."""
import io,json,os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from rehearsal.stage28.d1_overlay_transport import D1Rest
class Response(io.BytesIO):
    def __init__(self,obj):super().__init__(json.dumps(obj).encode())
class TestTransport(unittest.TestCase):
    def client(self):
        uid="11111111-1111-4111-8111-111111111111"
        with patch("urllib.request.urlopen",return_value=Response({"success":True,"result":{"uuid":uid,"name":"fixture"}})):
            return D1Rest("a"*32,"fixture-secret",uid,readonly=False,expected_name="fixture",allowed_ids={uid})
    def test_quota_numeric_and_no_retries(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{"BIR_FAILURE_REASON_PATH":str(Path(tmp)/"failure.json")}):
            for http in (429,200):
                d=self.client()
                body={"success":False,"errors":[{"code":7500,"message":"never serialize fixture-secret"}]}
                path=Path(os.environ["BIR_FAILURE_REASON_PATH"])
                path.unlink(missing_ok=True)
                err=HTTPError("https://example.invalid",http,"quota",{},Response(body))
                kw={"side_effect":err} if http==429 else {"return_value":Response(body)}
                with patch("urllib.request.urlopen",**kw) as request:
                    with self.assertRaises(RuntimeError):d.query("SELECT 1")
                    self.assertTrue(d.quota_exhausted)
                    self.assertFalse(d.uncertain_write)
                    self.assertEqual(json.loads(path.read_text()),{"http":http,"codes":[7500]})
                    with self.assertRaises(RuntimeError):d.query("SELECT 1")
                    self.assertEqual(request.call_count,1)
                other=self.client()
                other._failure(500,[{"code":123}])
                self.assertEqual(json.loads(path.read_text())["codes"],[7500])
    def test_nightly_threshold_clean_refusal(self):
        d=self.client()
        d.write_ceiling=25000
        d.metrics["rows_written"]=25000
        with patch("urllib.request.urlopen",return_value=Response({"success":True,"result":[{"success":True,"results":[{"n":1}],"meta":{"rows_read":1}}]})) as req:
            with self.assertRaisesRegex(RuntimeError,"Nightly"):
                d.execute("UPDATE bir_objects SET present=1")
            self.assertFalse(d.uncertain_write)
            self.assertEqual(req.call_count,0)
            self.assertEqual(d.query("SELECT 1 AS n"),[{"n":1}])
if __name__=="__main__":unittest.main()
