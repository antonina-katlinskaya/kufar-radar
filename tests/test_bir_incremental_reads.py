import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch
from radar.models import BirListing
from radar.store import save_bir

class LocalDB:
    def __init__(self):
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        self.conn.executescript(Path('schema.sql').read_text())
        self.reads=0
    def query(self, sql, args=()):
        rows=[dict(r) for r in self.conn.execute(sql,args)]
        self.reads+=len(rows)
        return rows
    def batch(self, stm):
        for sql,args in stm:
            self.conn.execute(sql,args)
        self.conn.commit()
    def get_state(self,key):
        return '2026-12-29T00:00:00+00:00'
    def add(self,key,active):
        self.conn.execute("INSERT INTO bir_objects(object_key,active,first_seen_at,last_seen_at,price_fast_eur,area,rooms,raw_json) VALUES(?,?,?,?,?,?,?,?)",
          (key,active,'first','last',100,40,1,'{}'))
    def row(self,key):
        return dict(self.conn.execute('SELECT * FROM bir_objects WHERE object_key=?',(key,)).fetchone())

class BirIncrementalReads(unittest.TestCase):
    def test_reads_only_active_and_returning_rows(self):
        db=LocalDB()
        for i in range(100): db.add(f'a{i:03}',1)
        for i in range(3000): db.add(f'z{i:04}',0)
        items=[BirListing(f'a{i:03}',price_fast_eur=100,area=40,rooms=1) for i in range(1,100)]
        items += [BirListing('z0020',price_fast_eur=100,area=40,rooms=1),
                  BirListing('new',price_fast_eur=120,area=40,rooms=1)]
        with patch('radar.store.now',return_value='2026-12-30T00:00:00+00:00'):
            save_bir(db,items)
        self.assertEqual(db.reads,101)
        self.assertEqual(db.row('z0020')['first_seen_at'],'first')
        self.assertEqual(db.row('z0020')['active'],1)
        self.assertEqual(db.row('a000')['active'],0)
        self.assertEqual(db.row('z0021')['last_seen_at'],'last')
        self.assertEqual(db.row('new')['active'],1)
        self.assertEqual(db.conn.execute('SELECT COUNT(*) FROM bir_versions').fetchone()[0],1)

    def test_reject_small_snapshot_before_writes(self):
        db=LocalDB()
        for i in range(100):db.add(f'a{i:03}',1)
        with self.assertRaisesRegex(RuntimeError,'Invalid Bir snapshot'):
            save_bir(db,[BirListing('a000')])
        self.assertEqual(db.conn.execute('SELECT COUNT(*) FROM bir_objects WHERE active=1').fetchone()[0],100)
        self.assertEqual(db.conn.execute('SELECT COUNT(*) FROM bir_versions').fetchone()[0],0)

    def test_bounded_returning_lookup(self):
        db=LocalDB()
        for i in range(160):db.add(f'z{i:03}',0)
        items=[BirListing(f'z{i:03}',price_fast_eur=100,area=40,rooms=1) for i in range(160)]
        save_bir(db,items)
        self.assertEqual(db.reads,160)
        self.assertEqual(db.conn.execute('SELECT COUNT(*) FROM bir_objects WHERE active=1').fetchone()[0],160)

if __name__=='__main__': unittest.main()
