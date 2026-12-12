"""Build a final anchor only from an already sealed, closed and idle cut.
No seal, DML, schedule change or gate opening. Run in a controlled cutover.
"""
import contextlib,gzip,json,os,sys
from pathlib import Path
import pysqlite3 as sqlite
from rehearsal.stage27.envelope import canonical,sha
from rehearsal.stage27.verify import restore_sql
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage29.daily_checkpoint import account_usage,allowance
from rehearsal.stage29.runtime_entry import Runtime,validate_config
from rehearsal.stage29.prepare_inactive_roles import BINDINGS
from rehearsal.stage29.precut_backup import export_pinned_baseline
from rehearsal.stage29.sparse_checkpoint import write_anchor,load_anchor_manifest

def check_closed(rt):
    if rt.gate.state()!=({"mode":"legacy","epoch":rt.cfg["epoch"]-1,"closed":1},[]):
        raise RuntimeError("Final anchor requires closed idle pre-activation gate")
    revisions={r:rt.clients[r].query("SELECT rev,expected FROM overlay_revision WHERE id=1") for r in ("bir","ads","bridge","shared")}
    if any(len(v)!=1 for v in revisions.values()):
        raise RuntimeError("Missing role revision")
    if rt.gate.state()!=({"mode":"legacy","epoch":rt.cfg["epoch"]-1,"closed":1},[]):
        raise RuntimeError("Gate changed")
    return revisions

def build(rt,source,archive,recipients,out):
    before=check_closed(rt)
    packets=[(r["metadata"],gzip.compress(canonical(r["packet"]))) for r in json.loads((archive/"packets.json").read_bytes())]
    manifest=write_anchor(source,{"bir-raw-history-01":archive/"bir-raw-history-01.sqlite"},packets,rt.cfg,recipients,out)
    digest=sha((out/"manifest.json").read_bytes())
    load_anchor_manifest(out,digest)
    if before!=check_closed(rt):
        raise RuntimeError("Closed cut changed during anchor construction; do not publish")
    return {"anchor_sha256":digest,"cut_id":rt.cfg["cut_id"],"files":len(manifest["files"]),"archive_refs":manifest["archive_refs"],"d1_writes":0,"gate_opened":False}

def open_closed_runtime(cfgfile):
    if os.getenv("STAGE29_FINAL_ANCHOR")!="1" or os.getenv("GITHUB_REPOSITORY")!="antonina-katlinskaya/kufar-radar":
        raise RuntimeError("Explicit controlled final anchor opt-in required")
    cfg=validate_config(json.loads(Path(cfgfile).read_bytes()))
    if cfg["bindings"]!=BINDINGS:
        raise RuntimeError("Unexpected physical bindings")
    account=os.environ["CF_ACCOUNT_ID"];token=os.environ["CF_D1_API_TOKEN"]
    usage=account_usage(account,os.environ["CF_D1_ANALYTICS_TOKEN"])
    allowance(usage,100000)
    allowed={v["id"] for v in BINDINGS.values()}
    clients={r:D1Rest(account,token,v["id"],readonly=True,expected_name=v["name"],allowed_ids=allowed) for r,v in BINDINGS.items()}
    rt=Runtime(cfg,clients)
    check_closed(rt)
    return rt,account,token

def main():
    if len(sys.argv)==3 and sys.argv[1]=="--preflight":
        rt,_,_=open_closed_runtime(sys.argv[2])
        print("STAGE29_FINAL_PREFLIGHT "+json.dumps({"cut_id":rt.cfg["cut_id"],"closed":True,"d1_writes":0},sort_keys=True),flush=True)
        return
    if len(sys.argv)==5 and sys.argv[1]=="--verify-publication":
        rt,_,_=open_closed_runtime(sys.argv[2])
        manifest,_=load_anchor_manifest(Path(sys.argv[3]),sys.argv[4])
        if manifest["config"]!=rt.cfg:
            raise RuntimeError("Published anchor identity differs")
        check_closed(rt)
        print("STAGE29_FINAL_PUBLICATION_READY "+json.dumps({"cut_id":rt.cfg["cut_id"],"anchor_sha256":sys.argv[4],"closed":True,"d1_writes":0},sort_keys=True),flush=True)
        return
    if len(sys.argv)!=5:
        raise SystemExit("Config, archive, new source and output are required")
    cfgfile,archive,source,out=map(Path,sys.argv[1:5])
    rt,account,token=open_closed_runtime(cfgfile)
    before=check_closed(rt)
    raw,_,_=export_pinned_baseline(account,token)
    with contextlib.closing(restore_sql(gzip.compress(raw),source,sqlite)) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
            raise RuntimeError("Export integrity failure")
    del raw
    if check_closed(rt)!=before:
        raise RuntimeError("Closed cut changed during export")
    rec=json.loads(Path("rehearsal/stage27/recipients.json").read_bytes())["recipients"]
    result=build(rt,source,archive,rec,out)
    if before!=check_closed(rt):
        raise RuntimeError("Closed cut changed; do not publish")
    print("STAGE29_FINAL_ANCHOR "+json.dumps(result,sort_keys=True),flush=True)

if __name__=="__main__":main()
