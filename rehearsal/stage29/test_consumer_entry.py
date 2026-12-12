"""Verify the new consumer entrypoints on the pinned real backup.
Never instantiate the production D1 or Telegram clients.
"""
def main():
    import asyncio,contextlib,copy,json,os,sys,types
    from datetime import datetime,timezone,timedelta
    from pathlib import Path
    from rehearsal.stage28.overlay_runtime import LocalDB,ROLES
    from rehearsal.stage28.cutover_rehearsal import dbopen
    from rehearsal.stage29.runtime_entry import Runtime
    from rehearsal.stage29.consumer_entry import radar_job,alerts_job,export_job
    from radar import main as radar_main,source_snapshot
    from realt_test import export_bir,bir_snapshot
    assert not os.getenv("CF_D1_API_TOKEN") and not os.getenv("CF_ACCOUNT_ID") and not os.getenv("TELEGRAM_BOT_TOKEN")
    root=Path(sys.argv[1]);config=json.loads((root/"config.json").read_text())
    clients={"baseline":LocalDB(dbopen(root/"baseline.sqlite",True))}
    clients.update({r:LocalDB(dbopen(root/(r+".sqlite"))) for r in ROLES})
    rt=Runtime(config,clients)
    try:
        # The operational radar run() still owns its existing DB and Telegram
        # transport. Exercise only actual snapshot functions via the injected
        # history binding, without starting either external service.
        latest=rt.dbs["bir"].query("SELECT checked_at FROM bir_scans WHERE status='ok' ORDER BY checked_at DESC LIMIT 1")[0]["checked_at"]
        clock=datetime.fromisoformat(latest.replace("Z","+00:00"))
        class Frozen(datetime):
            @classmethod
            def now(cls,tz=None):return clock.astimezone(tz) if tz else clock.replace(tzinfo=None)
        original_datetime=source_snapshot.datetime
        source_snapshot.datetime=Frozen
        async def snapshot_run():
            reader=radar_main.history_db()
            objects,stamp=radar_main.load_bir_snapshot(reader)
            assert stamp==latest and len(objects)==1049
            profiles=reader.query("SELECT profile_id,contact_names FROM kufar_profiles WHERE enabled=1 AND source='v7_census' ORDER BY profile_id")
            assert len(profiles)==25
            total=0
            for profile in profiles:
                rows,state=radar_main.load_kufar_profile_snapshot(reader,profile["profile_id"])
                total+=len(rows)
            assert total==5917
            return {"bir":len(objects),"profiles":len(profiles),"ads":total}
        try:radar=radar_job(rt,snapshot_run)
        finally:source_snapshot.datetime=original_datetime
        assert rt.owner is None
        class Store:
            def __init__(self):self.current={};self.writes=0
            def read(self):return self.current
            def write(self,payload):self.current=copy.deepcopy(payload);self.writes+=1
        store=Store()
        # Both the original payload builder and its decoder check the real
        # clock; freeze only the fixture clock, not the freshness rule.
        original_export_clock=export_bir.datetime;original_decode_clock=bir_snapshot.datetime
        export_bir.datetime=bir_snapshot.datetime=Frozen
        try:ex=export_job(rt,{"ok":True,"checked_at":latest},clock=clock,store=store,export_module=export_bir)
        finally:export_bir.datetime=original_export_clock;bir_snapshot.datetime=original_decode_clock
        assert ex["exported"]==1049 and store.writes==1
        again=export_job(rt,{"ok":True,"checked_at":latest},clock=clock,store=store,export_module=export_bir)
        assert again["export_skipped"]=="already exported" and store.writes==1
        try:export_job(rt,{"ok":True,"checked_at":latest},clock=clock+timedelta(hours=1),store=store,export_module=export_bir)
        except RuntimeError:pass
        else:raise AssertionError("Stale export accepted")
        # No Telegram transport, even if saved pending queue contains items.
        class Owner:
            def get_state(self,key):assert key=="telegram_chat_id";return "isolated"
        class Fake:
            def __init__(self):self.sent=0
            def send(self,*a,**kw):self.sent+=1;return {"ok":True}
        fake=Fake()
        # Choose quiet hours to prove routing of alert processing without
        # delivering any pre-existing queued notifications.
        night=clock.replace(hour=1,minute=0,second=0,microsecond=0)
        alerts=alerts_job(rt,Owner(),lambda:fake,clock=night)
        assert alerts["quiet_hours"] and fake.sent==0 and rt.owner is None
        assert rt.gate.state()[1]==[]
        print("STAGE29_CONSUMER_ENTRY "+json.dumps({"radar":radar,"export_rows":ex["exported"],"repeated_export_skipped":True,"stale_export_rejected":True,"alert_job":alerts,"real_telegram_messages":0,"real_github_exports":0,"production_writes":0},sort_keys=True),flush=True)
    finally:
        for db in clients.values():db.c.close()
if __name__=="__main__":main()
