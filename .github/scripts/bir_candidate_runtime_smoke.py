"""Read-only runtime parity check on the synchronized isolated Bir candidate.

Use the exact audited snapshot time for historical tests. This proves reader
compatibility, NOT present-day freshness or permission to switch production.
"""
import dataclasses,hashlib,json,os,sys,tempfile
from pathlib import Path
from datetime import datetime,timezone
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from radar import source_snapshot as reader
import bir_compact_copy_bootstrap as b
import bir_live_delta_plan as d

class Candidate:
    def query(self,statement,params=None):
        assert statement.lstrip().upper().startswith("SELECT")
        return b.query(statement,params or ())["results"]

class Local:
    def __init__(self,db):self.db=db
    def query(self,statement,params=None):
        assert statement.lstrip().upper().startswith("SELECT")
        cursor=self.db.execute(statement,params or ())
        names=[x[0] for x in cursor.description]
        return [dict(zip(names,r)) for r in cursor.fetchall()]

def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),default=str).encode()).hexdigest()

def result(call):
    try:
        items,state=call()
        values=[dataclasses.asdict(x) for x in items]
        values.sort(key=lambda x:str(x.get("object_key",x.get("ad_id",""))))
        return {"rows":len(items),"values":values,"state":state}
    except RuntimeError as exc:
        return {"expected_snapshot_guard":str(exc)}

def main():
    assert os.environ["CF_ACCOUNT_ID"]==b.ACCOUNT and os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    meta=b.api();assert meta["uuid"]==b.TARGET and meta["name"]==b.TARGET_NAME
    report=json.loads(Path("sync/bir-live-delta-report.json").read_text())
    assert report["status"]=="delta_verified" and report["synced_export_sha256"]==d.NEW_SHA
    with tempfile.TemporaryDirectory() as tmp:
        db=d.restore("fresh/bir-backup.enc",Path(tmp)/"snapshot.sqlite",d.NEW_SHA)
        local=Local(db);remote=Candidate()
        ref=local.query("SELECT MAX(checked_at) AS stamp FROM bir_scans WHERE status='ok'")[0]["stamp"]
        reference=datetime.fromisoformat(ref.replace("Z","+00:00"))
        class SnapshotClock(datetime):
            @classmethod
            def now(cls,tz=None):
                return reference.astimezone(tz) if tz else reference.replace(tzinfo=None)
        reader.datetime=SnapshotClock
        profiles_sql="SELECT profile_id,contact_names FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id"
        expected=local.query(profiles_sql)
        assert remote.query(profiles_sql)==expected and expected
        bir_a=result(lambda:reader.load_bir_snapshot(local))
        bir_b=result(lambda:reader.load_bir_snapshot(remote))
        assert bir_a==bir_b and bir_b.get("rows",0)>0,"BIR runtime reader parity failed"
        profiles=[]
        for r in expected:
            pid=r["profile_id"]
            a=result(lambda:reader.load_kufar_profile_snapshot(local,pid))
            z=result(lambda:reader.load_kufar_profile_snapshot(remote,pid))
            assert a==z,"Kufar runtime reader parity failed"
            profiles.append({"profile":pid,"rows":z.get("rows"),"guarded":bool(z.get("expected_snapshot_guard"))})
        out={"status":"reader_parity_verified","reference_time":reference.isoformat(),"bir_objects":bir_a["rows"],"census_profiles":len(profiles),"profiles_read":sum(1 for r in profiles if r["rows"] is not None),"profiles_with_same_snapshot_guard":sum(1 for r in profiles if r["guarded"]),"kufar_ads_read":sum(r["rows"] or 0 for r in profiles),"candidate_size":meta["file_size"],"production_reads":0,"production_writes":0,"cutover":"not_performed"}
        assert out["profiles_read"]>0 and out["kufar_ads_read"]>0
        Path("bir-runtime-smoke.json").write_text(json.dumps(out,indent=2))
        print("BIR_RUNTIME_SMOKE",json.dumps(out),flush=True)
if __name__=="__main__":main()
