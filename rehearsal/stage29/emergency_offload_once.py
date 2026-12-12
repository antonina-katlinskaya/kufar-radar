"""Single bounded use of the verified existing lossless offload.
No scheduled activation, no archive creation, no history row deletion.
"""
import hashlib,importlib.util,json,os,sys,subprocess
from pathlib import Path
from rehearsal.stage29.daily_checkpoint import account_usage,allowance
from rehearsal.stage29.prepare_inactive_roles import BINDINGS
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage29.d1_cutover_gate import RemoteGate
from rehearsal.stage29.baseline_freeze import user_tables
from rehearsal.stage29.runtime_entry import ORIGINAL

ARCHIVE_ID="fdb1168b-6b59-4c78-8986-8b1b68c36929"
MAIN_ID=BINDINGS["baseline"]["id"]
def main():
    if (os.getenv("GITHUB_REPOSITORY")!="antonina-katlinskaya/kufar-radar"
        or os.getenv("GITHUB_REF")!="refs/heads/rehearsal/stage29-readiness"
        or os.getenv("GITHUB_RUN_ATTEMPT")!="1"
        or os.getenv("STAGE29_EMERGENCY_OFFLOAD")!="200"):
        raise RuntimeError("One-time explicit authorization required")
    p=Path(".github/scripts/bir_cold_offload.py")
    data=p.read_bytes()
    assert hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()=="19526753b4abd49ae6902ddce659513c6685794f"
    assert json.loads(Path("rehearsal/stage29/archive_extension_inventory.json").read_text())==[]
    account=os.environ["CF_ACCOUNT_ID"];token=os.environ["CF_D1_API_TOKEN"]
    usage=account_usage(account,os.environ["CF_D1_ANALYTICS_TOKEN"])
    assert allowance(usage,10000)==10000 and usage["read"]<=4_000_000 and usage["write"]<=80_000
    base=D1Rest(account,token,MAIN_ID,readonly=True,expected_name=BINDINGS["baseline"]["name"],allowed_ids={MAIN_ID})
    gate=D1Rest(account,token,BINDINGS["shared"]["id"],readonly=True,expected_name=BINDINGS["shared"]["name"],allowed_ids={BINDINGS["shared"]["id"]})
    assert user_tables(base)==ORIGINAL
    assert RemoteGate(gate).state()==({"mode":"legacy","epoch":0,"closed":1},[])
    os.environ["OFFLOAD_LIMIT"]="200"
    spec=importlib.util.spec_from_file_location("existing_cold_offload",p);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    original=m.api;counts={"reads":0,"writes":0}
    def api(path,body=None,full=False):
        if body is not None:
            assert path in {"/"+MAIN_ID+"/query","/"+ARCHIVE_ID+"/query"}
            assert counts["reads"]<8000 and counts["writes"]<1500
            for stmt in body.get("batch",[body]):
                sql=stmt["sql"]
                assert sql.startswith(("SELECT ","INSERT OR IGNORE INTO raw_payloads(","UPDATE kufar_ads_live SET raw_json=","INSERT INTO service_state("))
                if path=="/"+ARCHIVE_ID+"/query":assert sql.startswith(("SELECT ","INSERT OR IGNORE INTO raw_payloads("))
                else:assert not sql.startswith("INSERT OR IGNORE INTO raw_payloads(")
        result=original(path,body,full)
        if path.endswith("/query"):
            for r in result:
                counts["reads"]+=r["meta"].get("rows_read",0);counts["writes"]+=r["meta"].get("rows_written",0)
            assert counts["reads"]<=10000 and counts["writes"]<=2000
        return result
    m.api=api
    def existing_only(*args):
        info=api("/"+ARCHIVE_ID)
        assert info["uuid"]==ARCHIVE_ID and info["name"]=="bir-raw-history-01" and int(info["file_size"])<30_000_000
        return "bir-raw-history-01",ARCHIVE_ID,False
    m.provision=existing_only
    # The existing script verifies the full encrypted packet after independent
    # download, then conditionally replaces only inactive raw payloads.
    m.main()
    print("STAGE29_EMERGENCY_OFFLOAD_USAGE "+json.dumps(counts),flush=True)
if __name__=="__main__":main()
