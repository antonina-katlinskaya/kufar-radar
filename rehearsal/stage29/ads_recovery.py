"""Independent sparse recovery for ad/event batches. Never route writers here."""
import hashlib,json,os
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage28.overlay_runtime import chunks,values_sql
from .prepare_inactive_roles import BINDINGS
from .runtime_entry import schema_metadata
from .daily_checkpoint import account_usage

DEST="22db9bf5-7195-46a5-8438-334d9ae51e42"
ADS="kufar_ads_live"
EVENTS="kufar_bridge_events"
WINDOW=["2026-12-14T16:08","2026-12-14T16:11"]
def check(ok,msg):
    if not ok:raise RuntimeError(msg)

def read_group(db):
    events=db.query("SELECT * FROM kufar_bridge_events INDEXED BY kufar_bridge_events_time_ad "
                    "WHERE observed_at>=? AND observed_at<? ORDER BY event_id",WINDOW)
    ids=sorted({e["ad_id"] for e in events})
    check(len(events)==len(ids)==214,"Unexpected recovery cohort")
    ads=[]
    for part in chunks(ids,16):
        ads+=db.query("SELECT * FROM kufar_ads_live WHERE ad_id IN ("+
                      ",".join("?" for _ in part)+") ORDER BY ad_id",part)
    check([a["ad_id"] for a in ads]==ids,"Incomplete ad coverage")
    seq,=db.query("SELECT seq FROM sqlite_sequence WHERE name=?",[EVENTS])
    check(seq["seq"]>=events[-1]["event_id"],"Invalid high water mark")
    return {ADS:ads,EVENTS:events,"seq":seq["seq"]}

def fingerprint(data):
    raw=json.dumps(data,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest(),len(raw)

def stage(dst,meta,data):
    check(not dst.query("SELECT name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' AND name<>'_cf_KV'"),
          "Recovery slot occupied")
    digest,size=fingerprint(data)
    check(size<4_000_000 and len(data[ADS])+len(data[EVENTS])<=500,"Outside isolated capture budget")
    ddl=[]
    for table in (ADS,EVENTS):
        m=meta[table]
        check(m["role"]=="ads","Unexpected ad role schema")
        ddl.extend((sql,[]) for sql in [m["ddl"],*m["indexes"]])
    dst.batch(ddl)
    for table in (ADS,EVENTS):
        cols=meta[table]["cols"]
        sql=values_sql(table,cols)
        for part in chunks(data[table],16):
            dst.batch([(sql,[row[k] for k in cols]) for row in part])
    dst.execute("UPDATE sqlite_sequence SET seq=? WHERE name=? AND seq<=?",[data["seq"],EVENTS,data["seq"]])
    guards=[(sql,[]) for t in (ADS,EVENTS) for sql in meta[t]["triggers"]]
    if guards:dst.batch(guards)
    check(sorted(x["sql"] for x in dst.query("SELECT sql FROM sqlite_schema WHERE type='trigger'"))==sorted(sql for sql,_ in guards),"Guard drift")
    dst.batch([("CREATE TRIGGER lock_"+t+"_"+op+" BEFORE "+op+" ON "+t+
                " BEGIN SELECT RAISE(ABORT,'sealed recovery sample'); END",[])
               for t in (ADS,EVENTS) for op in ("INSERT","UPDATE","DELETE")])
    check(fingerprint(read_group(dst))==(digest,size),"Independent readback failed")
    for t in (ADS,EVENTS):
        check(dst.query("SELECT count(*) AS n FROM "+t)==[{"n":len(data[t])}],"Extra rows")
    check(len(dst.query("SELECT name FROM sqlite_schema WHERE type='trigger' AND name GLOB 'lock_*'"))==6,
          "Recovery locks missing")
    return digest,size

def main():
    check(os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar" and
          os.environ["GITHUB_REF"]=="refs/heads/main" and os.environ["GITHUB_RUN_ATTEMPT"]=="1","Wrong context")
    account=os.environ["CF_ACCOUNT_ID"]
    usage=account_usage(account,os.environ["CF_D1_ANALYTICS_TOKEN"])
    check(usage["read"]<3_700_000 and usage["write"]<65_000,"Shared quota guard")
    def connect(key,name,ro):
        return D1Rest(account,os.environ["CF_D1_API_TOKEN"],key,readonly=ro,expected_name=name,allowed_ids={key})
    check(DEST not in {b["id"] for b in BINDINGS.values()},"Protected target")
    b=BINDINGS["baseline"]
    base=connect(b["id"],b["name"],True)
    dst=connect(DEST,"bir-stage29-ads-recovery",False)
    dst.write_ceiling=2000
    meta,_=schema_metadata(base)
    data=read_group(base)
    digest,size=stage(dst,meta,data)
    check(base.metrics["rows_written"]==0 and data==read_group(base),"Live source moved during copy")
    print("ADS_RECOVERY_VERIFIED",digest,size,"bytes",len(data[ADS]),"ads",len(data[EVENTS]),
          "events",data["seq"],"sequence",dict(base.metrics),dict(dst.metrics))

if __name__=="__main__":main()
