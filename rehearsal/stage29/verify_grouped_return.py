"""Replay real sealed ninth-DB cohort through the new SQL meters, in memory only."""
import os,sqlite3
from . import grouped_return as gr
from .ads_recovery import read_group,fingerprint,DEST,ADS,EVENTS,check
from .prepare_inactive_roles import BINDINGS,plan
from .runtime_entry import schema_metadata
from .trial_meter import readback,check_bir_batch
from .daily_checkpoint import account_usage
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage28.overlay_runtime import LocalDB,values_sql

def main():
    a=os.environ["CF_ACCOUNT_ID"]
    usage=account_usage(a,os.environ["CF_D1_ANALYTICS_TOKEN"])
    check(usage["read"]<3700000,"Read reserve")
    def connect(id,name):
        return D1Rest(a,os.environ["CF_D1_API_TOKEN"],id,expected_name=name,readonly=True,allowed_ids={id})
    base=connect(**BINDINGS["baseline"])
    src=connect(DEST,"bir-stage29-ads-recovery")
    meta,_=schema_metadata(base)
    size=base._req("",None)["file_size"]
    data=read_group(src)
    check(fingerprint(data)[0]=="135a22a707e84a7492e0f6309dd80d76f3078cf7f6868fa9c5bd4cfc5886bea8","Cohort drift")
    for role,stmts in gr.plans(meta).items():
        with sqlite3.connect(":memory:") as c:
            db=LocalDB(c)
            db.batch(plan(meta,role)[0])
            db.batch(stmts)
            readback(db,stmts)
            if role!="ads":continue
            for t in (ADS,EVENTS):
                cols=meta[t]["cols"]
                db.batch([(values_sql(t,cols),[r[k] for k in cols]) for r in data[t]])
            meter=db.query("SELECT n,b,b-saved AS physical FROM stage29_window WHERE id=1")[0]
            check(meter["n"]==428 and meter["physical"]<=gr.ADS_RETURN,"Peak not covered")
            print("REAL_GROUP",meter,flush=True)
            try:db.execute("INSERT INTO overlay_deleted_kufar_ads_live(ad_id) VALUES(?)",["overflow"])
            except sqlite3.IntegrityError:pass
            else:raise RuntimeError("Missing meter rejection")
            check(db.query("SELECT n FROM stage29_window WHERE id=1")==[{"n":428}],"Partial overflow")
    print("BIR",check_bir_batch(base,meta,gr.PHYSICAL,grouped=True),flush=True)
    print("SEALED_RESERVE",size,gr.check(size+32768,usage)["estimated_remaining_bytes"],flush=True)
    check(not any(d.metrics["rows_written"] for d in (base,src)),"Unexpected write")

if __name__=="__main__":main()
