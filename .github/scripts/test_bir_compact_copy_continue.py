"""Offline tests for exact range verification and resumable plan selection."""
import sqlite3
import unittest
from unittest.mock import patch
import bir_compact_copy_continue as c

class ContinuationTests(unittest.TestCase):
    def test_rowid_part_is_exact_and_detects_leftovers(self):
        src=sqlite3.connect(":memory:"); dst=sqlite3.connect(":memory:")
        for db in (src,dst):db.execute("CREATE TABLE x(id TEXT PRIMARY KEY,v TEXT)")
        src.executemany("INSERT INTO x(rowid,id,v) VALUES(?,?,?)",
                        [(i*2,str(i),"value "+str(i)) for i in range(1,42)])
        fields,keys,fp,n=c.p.shape(src,"x")
        rows=list(c.p.ordered(src,"x",fields,keys))
        part=c.make_part(1,"x",fields,rows,n)
        pr=c.prepared_part(src,[part],part,{})
        def query(sql,params=()):
            cur=dst.execute(sql,params)
            names=[col[0] for col in cur.description]
            return {"results":[dict(zip(names,row)) for row in cur]}
        with patch.object(c.b,"query",query):
            c.verify_range(pr,empty=True)
            dst.executescript(c.b.sql_bytes(pr[3]).decode())
            c.verify_range(pr)
            with self.assertRaises(AssertionError):c.verify_range(pr,empty=True)
            dst.execute("INSERT INTO x(rowid,id,v) VALUES(3,'extra','extra')")
            with self.assertRaises(AssertionError):c.verify_range(pr)
            dst.execute("DELETE FROM x WHERE rowid=3")
            dst.execute("UPDATE x SET v='different' WHERE rowid=4")
            with self.assertRaises(AssertionError):c.verify_range(pr)

    def test_without_rowid_composite_part_and_pending_selection(self):
        src=sqlite3.connect(":memory:");dst=sqlite3.connect(":memory:")
        for db in (src,dst):db.execute("CREATE TABLE x(a INTEGER,b TEXT,v INTEGER,PRIMARY KEY(a,b)) WITHOUT ROWID")
        src.executemany("INSERT INTO x VALUES(?,?,?)",[(i//5,str(i%5),i) for i in range(55)])
        fields,keys,fp,n=c.p.shape(src,"x")
        rows=list(c.p.ordered(src,"x",fields,keys))
        p1=c.make_part(1,"x",fields,rows[:23],n);p2=c.make_part(2,"x",fields,rows[23:],n)
        prep=c.prepared_part(src,[p1,p2],p2,{})
        def query(sql,params=()):
            cur=dst.execute(sql,params)
            return {"results":[dict(zip([x[0] for x in cur.description],row)) for row in cur]}
        with patch.object(c.b,"query",query):
            c.verify_range(prep,empty=True)
            dst.executescript(c.b.sql_bytes(prep[3]).decode())
            c.verify_range(prep)
            dst.execute("DELETE FROM x WHERE a=7 AND b='1'")
            with self.assertRaises(AssertionError):c.verify_range(prep)
        self.assertEqual(c.select_next([p1,p2],[c.descriptor(p1,True)])[0],p1)
        self.assertEqual(c.validate_ledger([c.descriptor(p1),c.descriptor(p2)],[p1,p2],["x"]),{"x":55})
        with self.assertRaises(AssertionError):c.validate_ledger([c.descriptor(p2)],[p1,p2],["x"])

    def test_guard_accounts_for_unreported_local_usage(self):
        old=c.METER.copy()
        try:
            c.METER.update(reads=1200,writes=800)
            with patch.object(c.b,"quota",return_value=True):
                self.assertTrue(c.allowed(8000,10000))
                self.assertEqual(c.b.WRITE_BUDGET,9300)
                self.assertEqual(c.b.READ_BUDGET,13200)
        finally:c.METER.update(old)

if __name__=="__main__":unittest.main()
