"""Explicit consumer entrypoints. Legacy operational Radar DB is untouched
by routing: only History reads and price-alert history state are replaced.
The live Telegram and export destinations are never invoked by tests.
"""
import asyncio, json, os, sys
from pathlib import Path
from datetime import datetime,timezone,timedelta
from contextlib import contextmanager
from .runtime_entry import remote_runtime,new_run_id
@contextmanager
def admitted(rt,kind):
    rt.acquire(new_run_id(kind))
    try:yield
    except Exception:
        # Keep the owner if there is an uncertain D1 acknowledgement.
        try:rt.release()
        except Exception:print("Unconfirmed history owner retained",file=sys.stderr)
        raise
    else:rt.release()
def radar_job(rt,run=None):
    from radar import main
    old=main.history_db
    with admitted(rt,"radar"):
        try:
            reader=rt.reader()
            main.history_db=lambda:reader
            return asyncio.run((run or main.run)())
        finally:main.history_db=old
def alerts_job(rt,owner_db=None,telegram_factory=None,clock=None):
    from rehearsal.stage24 import price_alerts
    if owner_db is None:
        from radar.d1 import D1
        owner_db=D1()
    if telegram_factory is None:
        from radar.telegram import Telegram
        telegram_factory=Telegram
    with admitted(rt,"alerts"):
        return price_alerts.main(owner_db=owner_db,bir_db=rt.role("bir"),ads_db=rt.role("ads"),
            bridge_db=rt.role("bridge"),shared_db=rt.role("shared"),telegram_factory=telegram_factory,clock=clock)
def export_job(rt,meta,clock=None,store=None,export_module=None):
    if export_module is None:
        from realt_test import export_bir as export_module
    clock=clock or datetime.now(timezone.utc)
    checked=meta["checked_at"];stamp=datetime.fromisoformat(checked.replace("Z","+00:00"))
    if not meta.get("ok") or not timedelta(minutes=-5)<=clock-stamp<=timedelta(minutes=35):
        raise RuntimeError("Original Bir scan is not fresh/successful")
    with admitted(rt,"export"):
        if store is None:store=export_module.GitHubFile('realt-bir-snapshot','realt_state/bir.json')
        previous=store.read()
        if previous.get("checked_at","")>=checked:return {"export_skipped":"already exported","checked_at":checked}
        db=rt.role("bir")
        # Export an internally coherent snapshot, not rows paired with a
        # scan time that changed while the consumer was collecting them.
        q="SELECT checked_at FROM bir_scans WHERE status='ok' ORDER BY checked_at DESC LIMIT 1"
        rev=db.rev()
        if db.query(q)!=[{"checked_at":checked}]:raise RuntimeError("Source scan advanced before export; retry from fresh metadata")
        rows=db.query(export_module.SQL)
        if db.rev()!=rev or db.query(q)!=[{"checked_at":checked}]:raise RuntimeError("Source changed during export; retry")
        out=export_module.payload(rows,checked)
        store.write(out)
        return {"exported":len(out["items"]),"checked_at":checked}
def main():
    if len(sys.argv)!=2 or sys.argv[1] not in ("radar","alerts","export"):raise SystemExit("Specify consumer")
    rt=remote_runtime(os.environ["STAGE29_RUNTIME_CONFIG"])
    kind=sys.argv[1]
    if kind=="radar":radar_job(rt)
    elif kind=="alerts":print(json.dumps(alerts_job(rt)))
    else:print(json.dumps(export_job(rt,json.loads(Path(os.environ["BIR_EXPORT_META_PATH"]).read_text()))))
    print("STAGE29_CONSUMER_USAGE "+json.dumps(rt.metrics(),sort_keys=True))
if __name__=="__main__":main()
