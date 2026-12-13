"""Persistent cutover gate candidate, fail-closed on lost owner.

Local SQLite test implementation, not a deployed GitHub/Cloudflare lock.
All writers must acquire this same coordinator BEFORE any D1 operation and
hold ownership until all in-flight operations are confirmed completed.
A crashed owner is deliberately never auto-expired: no fencing by time alone.
"""
import sqlite3,contextlib,tempfile,threading,concurrent.futures
from pathlib import Path
class Gate:
    def __init__(self,path):
        self.path=path
        with self.tx() as c:
            c.execute("CREATE TABLE IF NOT EXISTS control(id INTEGER PRIMARY KEY CHECK(id=1),mode TEXT NOT NULL,epoch INTEGER NOT NULL,closed INTEGER NOT NULL)")
            c.execute("INSERT OR IGNORE INTO control VALUES(1,'legacy',0,0)")
            c.execute("CREATE TABLE IF NOT EXISTS owners(run_id TEXT PRIMARY KEY,epoch INTEGER NOT NULL,mode TEXT NOT NULL)")
    @contextlib.contextmanager
    def tx(self):
        c=sqlite3.connect(self.path,timeout=10,isolation_level=None)
        try:
            c.execute("BEGIN IMMEDIATE");yield c;c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK");raise
        finally:c.close()
    def state(self):
        with self.tx() as c:return c.execute("SELECT mode,epoch,closed FROM control WHERE id=1").fetchone(),c.execute("SELECT COUNT(*) FROM owners").fetchone()[0]
    def enter(self,run_id,mode,epoch):
        with self.tx() as c:
            m,e,closed=c.execute("SELECT mode,epoch,closed FROM control WHERE id=1").fetchone()
            if closed or (m,e)!=(mode,epoch):raise RuntimeError("Writer refused")
            c.execute("INSERT INTO owners VALUES(?,?,?)",(run_id,epoch,mode))
    def leave(self,run_id,mode,epoch):
        with self.tx() as c:
            if c.execute("DELETE FROM owners WHERE run_id=? AND epoch=? AND mode=?",(run_id,epoch,mode)).rowcount!=1:raise RuntimeError("Unknown writer")
    def close(self,epoch):
        with self.tx() as c:
            if c.execute("UPDATE control SET closed=1 WHERE id=1 AND epoch=?",(epoch,)).rowcount!=1:raise RuntimeError("Stale gate")
    def switch(self,epoch,mode,*,roles_verified,backup_verified,quota_verified,all_writers_routed):
        if mode not in ("legacy","overlay"):raise ValueError("Invalid mode")
        if not (roles_verified and backup_verified and quota_verified and all_writers_routed):raise RuntimeError("Readiness gate failed")
        with self.tx() as c:
            if c.execute("SELECT COUNT(*) FROM owners").fetchone()[0]:raise RuntimeError("Writer still active or unconfirmed")
            if c.execute("UPDATE control SET mode=?,epoch=epoch+1,closed=0 WHERE id=1 AND epoch=? AND closed=1",(mode,epoch)).rowcount!=1:raise RuntimeError("Unsafe transition")
def reject(f):
    try:f()
    except (RuntimeError,sqlite3.IntegrityError):return
    raise AssertionError("Unsafe transition accepted")
def main():
    with tempfile.TemporaryDirectory() as t:
        p=Path(t)/"gate.sqlite";g=Gate(p);g.enter("in-flight","legacy",0)
        g.close(0)
        flags=dict(roles_verified=True,backup_verified=True,quota_verified=True,all_writers_routed=True)
        reject(lambda:Gate(p).switch(0,"overlay",**flags))
        reject(lambda:Gate(p).enter("late","legacy",0))
        assert Gate(p).state()==(("legacy",0,1),1)
        g.leave("in-flight","legacy",0)
        reject(lambda:g.switch(0,"overlay",**{**flags,"quota_verified":False}))
        g.switch(0,"overlay",**flags)
        reject(lambda:g.enter("stale","legacy",0))
        # Concurrent admission and close: either enter commits before close,
        # so switching waits, or admission is refused.
        barrier=threading.Barrier(2)
        def enter():
            barrier.wait()
            try:Gate(p).enter("race","overlay",1);return True
            except RuntimeError:return False
        def close():barrier.wait();Gate(p).close(1)
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            a=ex.submit(enter);b=ex.submit(close);admitted=a.result();b.result()
        if admitted:
            reject(lambda:g.switch(1,"legacy",**flags));g.leave("race","overlay",1)
        g.switch(1,"legacy",**flags)
        reject(lambda:g.enter("stale-overlay","overlay",1))
        assert Gate(p).state()==(("legacy",2,0),0)
        print("STAGE29_FENCE durable=true concurrent_admission_test=true stale_writer_rejected=true unknown_owner_blocks=true quota_failure_blocks=true actual_production_writers_routed=false")
if __name__=="__main__":main()
