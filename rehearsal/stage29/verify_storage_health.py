"""Read-only mocked regression: real backup business step, exact roles and quota."""
import copy,json,unittest
from datetime import datetime,timezone,timedelta
from pathlib import Path
from unittest.mock import patch
from rehearsal.stage29.storage_health import check_inventory,quota_check,check_backup,verified_config
from rehearsal.stage29.prepare_inactive_roles import BINDINGS
from rehearsal.stage29 import storage_watchdog as new
from notifications import storage_watchdog as old
NOW=datetime(2026,12,12,8,tzinfo=timezone.utc)
CFG={"version":1,"cut_id":"fixture-cut","epoch":1,"schema_digest":"b"*64,"bindings":BINDINGS}
ANCHOR="a"*64
REPO="owner/repo"
TAG="bir-overlay-checkpoint-20261212-123-1"
ASSETS=["bir.krb","ads.krb","bridge.krb","shared.krb","layout.krb"]
class TestHealth(unittest.TestCase):
    def setUp(self):
        self.inventory=[{"uuid":v["id"],"name":v["name"],"file_size":1024} for v in BINDINGS.values()]
        self.run={"id":123,"head_branch":"main","conclusion":"success","updated_at":"2026-12-12T00:15:00Z","run_attempt":1}
        self.job={"name":"checkpoint","conclusion":"success","steps":[{"name":"Publish only independently encrypted complete checkpoint","conclusion":"success"}]}
        self.manifest={"version":1,"type":"sparse-delta","anchor_sha256":ANCHOR,"cut_id":CFG["cut_id"],"epoch":1,"schema_digest":CFG["schema_digest"],"captured_at":"2026-12-12T00:10:00Z","files":[{"name":n,"bytes":100,"sha256":"c"*64} for n in ASSETS]}
        self.rel={"tag_name":TAG,"draft":False,"assets":[{"name":n,"size":100,"state":"uploaded","digest":"sha256:"+"c"*64} for n in ASSETS]+[{"name":"manifest.json","size":300,"state":"uploaded","browser_download_url":"https://github.com/"+REPO+"/releases/download/"+TAG+"/manifest.json"}]}
    def api(self,url,**kw):
        if "/actions/workflows/" in url:return {"workflow_runs":[self.run]}
        if "/jobs?" in url:return {"total_count":1,"jobs":[self.job]}
        if "/releases/tags/" in url:return self.rel
        if url.endswith("/manifest.json"):return self.manifest
        raise AssertionError("Unexpected call "+url)
    def backup(self):return check_backup(self.api,REPO,"fixture",CFG,ANCHOR,NOW)
    def test_inventory(self):
        self.assertEqual(verified_config(json.dumps(CFG)),CFG)
        self.assertEqual(check_inventory(CFG,self.inventory),{r:1024 for r in BINDINGS})
        for altered in (self.inventory[:-1],self.inventory+[self.inventory[0]]):
            with self.assertRaises((ValueError,RuntimeError)):check_inventory(CFG,altered)
        self.inventory[0]["name"]="wrong"
        with self.assertRaises(RuntimeError):check_inventory(CFG,self.inventory)
    def test_backup(self):
        self.assertEqual(self.backup()["tag"],TAG)
        self.job["conclusion"]="skipped"
        with self.assertRaises(RuntimeError):self.backup()
        self.job["conclusion"]="success";self.job["steps"][0]["conclusion"]="skipped"
        with self.assertRaises(RuntimeError):self.backup()
        self.job["steps"][0]["conclusion"]="success"
        self.rel["draft"]=True
        with self.assertRaises(RuntimeError):self.backup()
        self.rel["draft"]=False
        self.rel["assets"][0]["digest"]="sha256:"+"d"*64
        with self.assertRaises(RuntimeError):self.backup()
        self.rel["assets"][0]["digest"]="sha256:"+"c"*64
        self.manifest["anchor_sha256"]="f"*64
        with self.assertRaises(RuntimeError):self.backup()
        self.manifest["anchor_sha256"]=ANCHOR
        self.manifest["captured_at"]="2026-12-10T00:10:00Z"
        with self.assertRaises(RuntimeError):self.backup()
    def test_quota(self):
        row=lambda date,id,r,w:{"dimensions":{"date":date,"databaseId":id},"sum":{"rowsRead":r,"rowsWritten":w}}
        rows=[row("2026-12-11","a",4000000,60000),row("2026-12-11","b",600000,1000),row("2026-12-12","a",1000000,20000)]
        def api(*args,**kwargs):return {"data":{"viewer":{"accounts":[{"d1AnalyticsAdaptiveGroups":rows}]}}}
        totals,problems=quota_check(api,"a"*32,"fixture",NOW)
        self.assertEqual(totals["2026-12-11"],{"read":4600000,"write":61000})
        self.assertIn("quota_reserve",problems)
        rows.pop(1)
        self.assertFalse(quota_check(api,"a"*32,"fixture",NOW)[1])
        rows.append(rows[0])
        with self.assertRaises(RuntimeError):quota_check(api,"a"*32,"fixture",NOW)
    def test_old_watchdog_and_recovery_policy_retained(self):
        self.assertEqual(new.DATABASES,old.DATABASES)
        self.assertEqual(new.EXTERNAL_WORKFLOWS,old.EXTERNAL_WORKFLOWS)
        self.assertEqual((new.WARN_BYTES,new.CRITICAL_BYTES),(old.WARN_BYTES,old.CRITICAL_BYTES))
        before=json.loads(Path(".github/scripts/maintenance-recovery.json").read_text())
        after=json.loads(Path("rehearsal/stage29/workflow_candidates/maintenance-recovery.json").read_text())
        self.assertEqual(before["sources"],after["sources"])
        self.assertEqual(after["targets"],[["stage29-daily-checkpoint.yml","checkpoint",3,5],["storage-watchdog.yml","check",8,15]])
        self.assertTrue(set(before["paused_targets"])<=set(after["paused_targets"]))
if __name__=="__main__":unittest.main()
