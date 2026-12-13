"""Verify inactive replacement workflows preserve original schedules and delivery."""
import os,sys,unittest
from pathlib import Path
import yaml
ROOT=Path("rehearsal/stage29/workflow_candidates")
class TestRouting(unittest.TestCase):
    def test_routes(self):
        for name,job,expected in [
            ("radar.yml","scan",["collector_entry.mjs bir","collector_entry.mjs bridge","consumer_entry radar"]),
            ("bir-history.yml","scan",["collector_entry.mjs bir","consumer_entry export"]),
            ("bir-detail-nightly.yml","refresh",["collector_entry.mjs nightly"]),
            ("price-alerts.yml","send",["consumer_entry alerts"])]:
            old=yaml.load((Path(".github/workflows")/name).read_text(),Loader=yaml.BaseLoader)
            candidate=yaml.load((ROOT/name).read_text(),Loader=yaml.BaseLoader)
            for k in ("name","on","permissions","concurrency"):
                self.assertEqual(old[k],candidate[k],name+" "+k)
            o=old["jobs"][job];n=candidate["jobs"][job]
            self.assertEqual(o["timeout-minutes"],n["timeout-minutes"])
            self.assertIn("refs/heads/main",n["if"]);self.assertIn("STAGE29_RUNTIME_ENABLED",n["if"])
            self.assertEqual({k:v for k,v in old["jobs"].items() if k!=job},{k:v for k,v in candidate["jobs"].items() if k!=job})
            runs="\n".join(s.get("run","") for s in n["steps"])
            for x in expected:self.assertIn(x,runs)
            for x in ("node bir-history/run.mjs","node cloudflare-bridge/run.mjs","python -m radar.main","python -m realt_test.export_bir","python -m notifications.price_alerts"):
                self.assertNotIn(x,runs)
            self.assertNotIn("BIR_D1_DATABASE_ID",(ROOT/name).read_text())
            self.assertIn("workflow_config",runs)
            # All non-routed technical/notification steps remain byte-for-byte equivalent as parsed.
            for s in o["steps"]:
                if s.get("name","").startswith(("Check owner","Deliver owner","Cache owner","Notify owner","Compact obsolete")):
                    self.assertIn(s,n["steps"])
            if name=="radar.yml":
                self.assertIn("7500",runs)
                self.assertIn("for attempt in 1 2 3",runs)
                self.assertIn("for attempt in 1 2",runs)
if __name__=="__main__":unittest.main()
