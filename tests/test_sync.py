"""tracker.sync against a fake Gmail service and an in-memory database (no network)."""

import sqlite3
import unittest
from datetime import datetime, timezone
from unittest import mock

import httplib2
from googleapiclient.errors import HttpError

from tracker import db, sync


def _http_error(status: int) -> HttpError:
    return HttpError(httplib2.Response({"status": status}), b'{"error": "fake"}')


class _Request:
    def __init__(self, fn):
        self._fn = fn

    def execute(self, num_retries=0):
        return self._fn()


class FakeGmail:
    """Just enough of users()/history()/messages() for sync.py."""

    def __init__(self, history_status: int | None = None):
        self.history_status = history_status  # e.g. 404 to reject the start ID

    def users(self):
        return self

    history = messages = users

    def getProfile(self, userId):
        return _Request(lambda: {"emailAddress": "me@example.com", "historyId": "900"})

    def list(self, **kw):
        if "startHistoryId" in kw:  # history().list
            if self.history_status:
                return _Request(lambda: (_ for _ in ()).throw(_http_error(self.history_status)))
            if kw.get("pageToken") is None:
                return _Request(lambda: {
                    "history": [{"messagesAdded": [{"message": {"id": "m2"}}, {"message": {"id": "d1"}}]}],
                    "historyId": "950",
                    "nextPageToken": "p2",
                })
            return _Request(lambda: {
                "history": [{"messagesAdded": [
                    {"message": {"id": "m1"}}, {"message": {"id": "m2"}}, {"message": {"id": "gone"}},
                ]}],
                "historyId": "960",
            })
        # messages().list (fallback)
        assert kw["includeSpamTrash"] is True and "-in:drafts" in kw["q"]
        return _Request(lambda: {
            "messages": [{"id": f"m{i}"} for i in range(kw["maxResults"])],
            "nextPageToken": "more",
        })

    def get(self, userId, id, format):
        assert format == "full"
        if id == "gone":
            return _Request(lambda: (_ for _ in ()).throw(_http_error(404)))
        labels = ["DRAFT"] if id == "d1" else ["INBOX"]
        # Higher number = older, so sorting must reverse the list order.
        date = str(1000 - int(id[1:])) if id[1:].isdigit() else "0"
        return _Request(lambda: {"id": id, "labelIds": labels, "internalDate": date})


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        for target, kwargs in (
            ("tracker.sync.get_credentials", {"return_value": None}),
            ("tracker.db.load_config", {"return_value": {"fallback_email_count": 5}}),
        ):
            patcher = mock.patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_sync(self, service, conn=None):
        with mock.patch("tracker.sync.build", return_value=service):
            return sync.sync(self.conn if conn is None else conn)

    def add_previous_run(self, latest_history_id=500):
        db.record_success(
            self.conn,
            started_at=datetime.now(timezone.utc),
            start_history_id=None,
            latest_history_id=latest_history_id,
            mails_scraped=1,
        )

    def test_first_run_falls_back_to_newest_n(self):
        result = self.run_sync(FakeGmail())
        self.assertTrue(result.used_fallback)
        self.assertEqual(result.fallback_reason, "no previous run")
        self.assertEqual(result.mails_scraped, 5)
        self.assertIsNone(result.start_history_id)
        self.assertEqual(result.latest_history_id, 900)  # profile snapshot
        self.assertEqual(result.account_email, "me@example.com")

    def test_history_path(self):
        self.add_previous_run(500)
        result = self.run_sync(FakeGmail())
        self.assertFalse(result.used_fallback)
        self.assertEqual(result.start_history_id, 500)
        self.assertEqual(result.latest_history_id, 960)  # last page
        # de-duplicated, draft dropped, deleted message skipped, oldest first
        self.assertEqual([m["id"] for m in result.messages], ["m2", "m1"])

    def test_rejected_history_id_falls_back(self):
        self.add_previous_run(1)
        result = self.run_sync(FakeGmail(history_status=404))
        self.assertTrue(result.used_fallback)
        self.assertIn("rejected by Gmail", result.fallback_reason)
        self.assertEqual(result.mails_scraped, 5)

    def test_other_history_errors_raise(self):
        self.add_previous_run(500)
        with self.assertRaises(HttpError):
            self.run_sync(FakeGmail(history_status=500))

    def test_failed_history_lookup_falls_back(self):
        closed = sqlite3.connect(":memory:")
        closed.close()
        result = self.run_sync(FakeGmail(), conn=closed)
        self.assertTrue(result.used_fallback)
        self.assertIn("history ID lookup failed", result.fallback_reason)


if __name__ == "__main__":
    unittest.main()
