import unittest
from unittest.mock import patch
from notifications import storage_maintenance

class RetentionTests(unittest.TestCase):
    def test_only_authorized_unlinked_profile_cleanup(self):
        sql = storage_maintenance.orphan_sql()
        self.assertTrue(sql.startswith("DELETE FROM kufar_profiles WHERE source='market_discovery'"))
        self.assertIn("LIMIT ?", sql)
        self.assertIn("julianday(first_seen)<julianday(?)", sql)
        for table in storage_maintenance.REFERENCE_TABLES:
            self.assertIn(f"profile_id NOT IN (SELECT profile_id FROM {table}", sql)
        self.assertEqual(sql.count('DELETE FROM'), 1)

    def test_archive_schema_guard_detects_compact_profile_tables(self):
        sql = storage_maintenance.archive_schema_sql()
        self.assertIn("compact_profile_blocks", sql)
        self.assertIn("compact_profile_lookup", sql)
        self.assertIn("compact_profile_buckets", sql)

    def test_legacy_entry_point_does_not_call_database(self):
        with patch("urllib.request.urlopen", side_effect=AssertionError("Unexpected database request")) as request:
            storage_maintenance.run()
            request.assert_not_called()

if __name__ == '__main__':
    unittest.main()
