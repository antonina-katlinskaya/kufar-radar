"""One-off offline recovery asset and physical readback on the isolated D1."""
import json,os,subprocess,tempfile
from pathlib import Path
from .ads_recovery import ADS,EVENTS,read_group,fingerprint,check
from .return_store import persist
from .recovery_journal import connect
from .daily_checkpoint import account_usage
from .sparse_checkpoint import write_asset
from rehearsal.stage27.envelope import sha

def save(data,plan):
    repo="antonina-katlinskaya/kufar-radar"
    check(os.environ["GITHUB_REPOSITORY"]==repo and os.environ["GITHUB_REF"]=="refs/heads/main","Wrong repository")
    import uuid
    # A retry never overwrites a draft or a published independent copy.
    tag="bir-return-data-"+plan+"-"+uuid.uuid4().hex[:12]
    recipients=json.loads(Path("rehearsal/stage27/recipients.json").read_bytes())["recipients"]
    def gh(*args):
        subprocess.run(["gh","release",*args,"-R",repo],check=True,stdout=subprocess.DEVNULL)
    with tempfile.TemporaryDirectory() as t:
        root=Path(t)
        raw=json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()
        name="return-data.krb"
        record=write_asset(root,name,raw,dict(kind="return-data",plan=plan,file_sha256=sha(raw)),recipients)
        gh("create",tag,"--draft","--latest=false","--target",os.environ["GITHUB_SHA"],"--title",tag,
           "--notes","Encrypted return data. SHA256 "+record["sha256"],str(root/name))
        gh("download",tag,"-p",name,"-D",str(root/"check"))
        check((root/name).read_bytes()==(root/"check"/name).read_bytes(),"Independent readback failed")
        gh("edit",tag,"--draft=false","--latest=false")
        print("RETURN_ASSET",tag,record["sha256"])

def main():
    account=os.environ["CF_ACCOUNT_ID"]
    usage=account_usage(account,os.environ["CF_D1_ANALYTICS_TOKEN"])
    check(usage["read"]<3_700_000 and usage["write"]<67000,"Quota guard")
    db=connect(account,os.environ["CF_D1_API_TOKEN"])
    db.write_ceiling=350
    def guard():
        check(not db.uncertain_write and db.metrics["rows_written"]<350 and
              db.metrics["rows_read"]<10000,"Recovery budget exhausted")
    check(db._req("",None)["file_size"]<10000000,"Unexpected isolated size")
    group=read_group(db)
    plan=fingerprint(group)[0]
    check(plan=="135a22a707e84a7492e0f6309dd80d76f3078cf7f6868fa9c5bd4cfc5886bea8","Sample mismatch")
    data={ADS:dict(rows=group[ADS],deleted=[],seq=None),EVENTS:dict(rows=group[EVENTS],deleted=[],seq=group["seq"])}
    projected,items=persist(db,data,guard)
    check(projected[EVENTS]==data[EVENTS] and fingerprint(read_group(db))[0]==plan,"Events changed")
    save(dict(projected=projected,payloads=items),plan)
    print("RETURN_READY",len(items),len(group[EVENTS]),group["seq"],fingerprint(data)[1],fingerprint(projected)[1],dict(db.metrics))
if __name__=="__main__":main()
