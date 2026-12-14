import sqlite3,unittest
from rehearsal.stage28.overlay_runtime import LocalDB
from rehearsal.stage29.recovery_journal import stage,ORIGINAL,digest

class Journal(unittest.TestCase):
    def test_resume(self):
        with sqlite3.connect(":memory:") as c:
            db=LocalDB(c)
            cfg={"cut_id":"unit"}
            data={t:dict(rows=[],deleted=[],seq=None) for t in ORIGINAL}
            data["kufar_bridge_events"].update(seq=122216,rows=[dict(event_id=122216,new_value="я"*220000)])
            data["kufar_price_alert_queue"].update(seq=40,rows=[dict(id=40,status="sent")])
            def run(guard=lambda:None):
                return stage(db,cfg,data,digest(dict(config=cfg,delta=data)),guard)
            steps=iter(range(2))
            with self.assertRaises(StopIteration):run(lambda:next(steps))
            self.assertEqual(db.query("SELECT COUNT(*) n FROM stage29_return_parts")[0]["n"],8)
            self.assertEqual(run(),data)
            writes=db.writes
            self.assertEqual(run(),data)
            self.assertEqual(db.writes,writes)
            data["kufar_price_alert_queue"]["rows"][0]["status"]="pending"
            with self.assertRaises(RuntimeError):run()
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM stage29_return_parts")
