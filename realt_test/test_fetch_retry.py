import unittest
from unittest.mock import patch, MagicMock
from urllib.error import HTTPError
from realt_test.sources import fetch

class FetchRetryTests(unittest.TestCase):
    @patch("realt_test.sources.time.sleep")
    @patch("realt_test.sources.urlopen")
    def test_503_then_success(self, opening, sleep):
        response=MagicMock()
        response.__enter__.return_value.read.return_value=b"ok"
        opening.side_effect=[HTTPError("https://example.com",503,"Unavailable",{},None),response]
        self.assertEqual(fetch("https://example.com"),b"ok")
        self.assertEqual(opening.call_count,2)
        sleep.assert_called_once_with(2)

    @patch("realt_test.sources.time.sleep")
    @patch("realt_test.sources.urlopen")
    def test_bounded_failure(self, opening, sleep):
        opening.side_effect=HTTPError("https://example.com",503,"Unavailable",{},None)
        with self.assertRaises(HTTPError):
            fetch("https://example.com")
        self.assertEqual(opening.call_count,3)
        self.assertEqual(sleep.call_count,2)

    @patch("realt_test.sources.time.sleep")
    @patch("realt_test.sources.urlopen")
    def test_404_not_retried(self, opening, sleep):
        opening.side_effect=HTTPError("https://example.com",404,"Missing",{},None)
        with self.assertRaises(HTTPError):
            fetch("https://example.com")
        self.assertEqual(opening.call_count,1)
        sleep.assert_not_called()
