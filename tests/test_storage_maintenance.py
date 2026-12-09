import unittest
from unittest.mock import patch
from notifications import storage_maintenance

class RetentionTests(unittest.TestCase):
    def test_no_age_based_destructive_tasks(self):
        self.assertEqual(storage_maintenance.TASKS, ())

    def test_legacy_entry_point_does_not_call_database(self):
        with patch("urllib.request.urlopen", side_effect=AssertionError("Unexpected database request")) as request:
            storage_maintenance.run()
            request.assert_not_called()

if __name__ == '__main__':
    unittest.main()
