import sqlite3
import json
import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from radar import audit, source_snapshot
from radar.models import KufarListing


class SQLiteAuditDB:
    def __init__(self):
        self.conn=sqlite3.connect(':memory:')
        self.conn.row_factory=sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE events(id INTEGER PRIMARY KEY,ad_id TEXT,field_name TEXT,active INTEGER,occurred_at TEXT,signature TEXT);
            CREATE INDEX idx_events_active ON events(active,ad_id);
            CREATE INDEX idx_events_active_occurred ON events(active,occurred_at);
            CREATE TABLE matches(ad_id TEXT,object_key TEXT,confidence TEXT,updated_at TEXT);
            CREATE TABLE kufar_versions(id INTEGER PRIMARY KEY,ad_id TEXT,observed_at TEXT);
        """)
        self.queries=[]
        self.conn.executemany('INSERT INTO events VALUES(?,?,?,?,?,?)', [
            (1,'a','price',1,'2099-01-01','old'),
            (2,'a','price',1,'2099-01-02','new'),
            (3,'b','area',1,'2099-01-01','other'),
            (4,'a','area',0,'2099-01-01','inactive'),
            (5,'a','year',1,'2000-01-01','outside_cutoff'),
        ])
    def query(self,sql,params=None):
        self.queries.append((sql,params))
        return [dict(r) for r in self.conn.execute(sql,params or [])]
    def batch(self,statements):
        if statements:
            raise AssertionError('Read optimization must not produce writes')
    def close(self):
        self.conn.close()


class BoundedAuditReadsTest(unittest.TestCase):
    def test_no_targets_no_db_reads(self):
        db=SQLiteAuditDB()
        self.addCleanup(db.close)
        with patch.object(audit,'current_bir') as current, patch.object(audit,'inactive_bir') as inactive:
            s=audit.AuditSession(db,[],only_targets=True)
            self.assertEqual(s.active,{})
            self.assertEqual(s.flush(),0)
            current.assert_not_called()
            inactive.assert_not_called()
        self.assertFalse(db.queries)
        with self.assertRaises(ValueError):
            s.audit(SimpleNamespace(ad_id='not-requested'))
        with self.assertRaises(ValueError):
            s.sync(SimpleNamespace(ad_id='not-requested'),{})

    def test_small_target_uses_index_and_same_latest_event(self):
        db=SQLiteAuditDB()
        self.addCleanup(db.close)
        with patch.object(audit,'current_bir',return_value=[]), patch.object(audit,'inactive_bir',return_value=[]) as inactive:
            old=audit.AuditSession(db,['a'])
            inactive.assert_called_once()
            db.queries.clear()
            inactive.reset_mock()
            s=audit.AuditSession(db,['a','a'],only_targets=True)
            self.assertEqual(s.active,{'a':old.active['a']})
            self.assertEqual(s.active['a']['price']['signature'],'new')
            inactive.assert_not_called()
        event_queries=[sql for sql,_ in db.queries if 'FROM events' in sql]
        self.assertEqual(len(event_queries),1)
        self.assertIn('INDEXED BY idx_events_active',event_queries[0])

    def test_large_target_batch_keeps_single_full_scan_and_filters(self):
        db=SQLiteAuditDB()
        self.addCleanup(db.close)
        with patch.object(audit,'current_bir',return_value=[]), patch.object(audit,'inactive_bir',return_value=[]):
            s=audit.AuditSession(db,['a']+[f'unknown-{i}' for i in range(75)],only_targets=True)
        self.assertEqual(set(s.active),{'a'})
        self.assertEqual(len([q for q,_ in db.queries if 'FROM events' in q]),1)

    def test_inactive_inventory_is_loaded_only_if_needed_and_reused(self):
        db=SQLiteAuditDB()
        self.addCleanup(db.close)
        empty=SimpleNamespace(obj=None,reference=None,confidence='NONE',mismatches={},reason='no match')
        with patch.object(audit,'current_bir',return_value=[]), patch.object(audit,'inactive_bir',return_value=[]) as inactive, \
             patch.object(audit,'inventory_first_match',return_value=SimpleNamespace(object_key='ok')) as inventory, \
             patch.object(audit,'match_new',return_value=empty), patch.object(audit,'match_for_audit_field',return_value=empty), \
             patch.object(audit,'is_mw_claimed',return_value=True), patch.object(audit,'strict_tuple_complete',return_value=False):
            s=audit.AuditSession(db,['a','b'],only_targets=True)
            k=SimpleNamespace(ad_id='a')
            self.assertEqual(s.audit(k)['status'],'OK')
            inactive.assert_not_called()
            inventory.return_value=None
            self.assertEqual(s.audit(k)['status'],'INSUFFICIENT')
            self.assertEqual(s.audit(SimpleNamespace(ad_id='b'))['status'],'INSUFFICIENT')
            inactive.assert_called_once_with(db)


class CachedBirReadTest(unittest.TestCase):
    def test_unchanged_fresh_scan_reads_only_metadata(self):
        stamp=datetime.now(timezone.utc).isoformat()
        class DB:
            def __init__(self): self.calls=[]
            def query(self,sql,params=None):
                self.calls.append(sql)
                if 'FROM bir_scans' not in sql: raise AssertionError('Unexpected full inventory read')
                return [{'checked_at':stamp,'parsed_count':900}]
        db=DB()
        self.assertEqual(source_snapshot.load_bir_snapshot(db,skip_checked_at=stamp),(None,stamp))
        self.assertEqual(len(db.calls),1)

    def test_stale_scan_never_reused_even_if_timestamp_matches(self):
        stamp=(datetime.now(timezone.utc)-timedelta(hours=2)).isoformat()
        class DB:
            def query(self,sql,params=None):
                if 'FROM bir_objects' in sql: raise AssertionError('Unexpected inventory read')
                if 'parsed_count' in sql: return [{'checked_at':stamp,'parsed_count':900}]
                return [{'status':'ok'}]
        with self.assertRaisesRegex(RuntimeError,'stale'):
            source_snapshot.load_bir_snapshot(DB(),skip_checked_at=stamp)

    def test_changed_scan_or_no_cache_loads_inventory(self):
        stamp=datetime.now(timezone.utc).isoformat()
        class DB:
            def __init__(self): self.calls=[]
            def query(self,sql,params=None):
                self.calls.append(sql)
                if 'FROM bir_objects' in sql:
                    assert params == [stamp]
                    return [{'id':'1','house':'H','detail_json':'{}',
                             'listing_json':json.dumps({'raw_html':'<td class="item__price flat" style="color:#007952"><span class="tprice">59923 €</span></td>'})}]
                if 'FROM bir_scans' in sql: return [{'checked_at':stamp,'parsed_count':1}]
                raise AssertionError(sql)
        for kwargs in ({},{'skip_checked_at':'old'}):
            db=DB()
            items,checked=source_snapshot.load_bir_snapshot(db,**kwargs)
            self.assertEqual(checked,stamp)
            self.assertEqual([x.object_key for x in items],['1'])
            self.assertEqual(len(db.calls),2)

    def test_empty_or_changed_scan_fails_closed(self):
        stamp=datetime.now(timezone.utc).isoformat()
        class DB:
            def query(self,sql,params=None):
                if 'FROM bir_objects' in sql:
                    assert params == [stamp]
                    return []
                return [{'checked_at':stamp,'parsed_count':900}]
        with self.assertRaisesRegex(RuntimeError,'empty or changed'):
            source_snapshot.load_bir_snapshot(DB())
