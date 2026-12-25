"""scripts.export_emails: CSV rows built from synthetic Gmail messages."""

import csv
import tempfile
import unittest
from pathlib import Path

from scripts.export_emails import COLUMNS, to_row, write_csv
from tests.test_process import _message, _part


class ExportEmailsTest(unittest.TestCase):
    def test_row_columns_and_is_job_false(self):
        row, ok = to_row(_message(parts=[_part("text/plain", "Hi there")]))
        self.assertTrue(ok)
        self.assertEqual(len(row), len(COLUMNS))
        self.assertEqual(COLUMNS[-1], "is_job")
        self.assertEqual(dict(zip(COLUMNS, row)), {
            "message_id": "msg1",
            "thread_id": "thr1",
            "date_utc": "2025-12-22T10:40:00+00:00",
            "sender_name": "Jane Doe",
            "sender_address": "jane@example.com",
            "subject": "Hello",
            "labels": "INBOX;UNREAD",
            "body": "Hi there",
            "is_job": "False",
        })

    def test_round_trip_keeps_multiline_body(self):
        body = 'Line one, with a comma\nLine "two"\n\nÉmoji ✓'
        row, _ = to_row(_message(parts=[_part("text/plain", body)]))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.csv"
            write_csv([row, row], path)
            with open(path, encoding="utf-8-sig", newline="") as f:
                read = list(csv.reader(f))
        self.assertEqual(read[0], COLUMNS)
        self.assertEqual(len(read), 3)
        self.assertEqual(read[1][COLUMNS.index("body")], body)

    def test_unparseable_message_still_gets_a_row(self):
        broken = {"id": "bad1", "threadId": "t", "internalDate": "1766400000000",
                  "labelIds": ["SPAM"], "snippet": "snip"}  # no payload
        row, ok = to_row(broken)
        self.assertFalse(ok)
        self.assertEqual(row[0], "bad1")
        self.assertEqual(row[COLUMNS.index("labels")], "SPAM")
        self.assertEqual(row[COLUMNS.index("body")], "snip")
        self.assertEqual(row[-1], "False")


if __name__ == "__main__":
    unittest.main()
