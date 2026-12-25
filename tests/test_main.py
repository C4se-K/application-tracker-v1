"""tracker.main's cycle with a stubbed sync() and process() and an in-memory database."""

import unittest
from unittest import mock

from tracker import db, main
from tracker.sync import SyncResult


def _result(ids=("m0", "m1", "m2", "m3")) -> SyncResult:
    return SyncResult(
        messages=[{"id": i} for i in ids],
        account_email="me@example.com",
        start_history_id=500,
        latest_history_id=600,
        used_fallback=False,
    )


class RunCycleTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)

    def runs(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM scrape_runs ORDER BY id")]

    def run_cycle(self, sync_fn, process_fn):
        with mock.patch("tracker.main.sync.sync", sync_fn), \
             mock.patch("tracker.main.process", process_fn), \
             self.assertLogs("application-tracker", level="INFO"):
            main.run_cycle(self.conn)

    def test_success_processes_oldest_first_and_records_run(self):
        seen = []
        self.run_cycle(lambda conn: _result(), lambda m, conn: seen.append(m["id"]))
        self.assertEqual(seen, ["m0", "m1", "m2", "m3"])
        [run] = self.runs()
        self.assertEqual(run["succeeded"], 1)
        self.assertEqual(run["start_history_id"], 500)
        self.assertEqual(run["latest_history_id"], 600)
        self.assertEqual(run["mails_scraped"], 4)
        self.assertEqual(run["account_email"], "me@example.com")
        self.assertEqual(db.unaudited_process_errors(self.conn), [])

    def test_failing_email_is_logged_and_batch_still_succeeds(self):
        seen = []

        def process(message, conn):
            seen.append(message["id"])
            if message["id"] == "m2":
                raise ValueError("boom")

        self.run_cycle(lambda conn: _result(), process)
        self.assertEqual(seen, ["m0", "m1", "m2", "m3"])
        [run] = self.runs()
        self.assertEqual(run["succeeded"], 1)
        [error] = db.unaudited_process_errors(self.conn)
        self.assertEqual(error["message_id"], "m2")
        self.assertEqual(error["error_type"], "ValueError")
        self.assertEqual(error["error_message"], "boom")
        self.assertEqual(error["audited"], 0)
        self.assertEqual(error["scrape_run_id"], run["id"])
        self.assertIn("Traceback", error["traceback"])

        db.mark_process_error_audited(self.conn, error["id"])
        self.assertEqual(db.unaudited_process_errors(self.conn), [])

    def test_sync_failure_is_recorded_and_raised(self):
        def failing_sync(conn):
            raise RuntimeError("gmail down")

        with mock.patch("tracker.main.sync.sync", failing_sync):
            with self.assertRaises(RuntimeError):
                main.run_cycle(self.conn)
        [run] = self.runs()
        self.assertEqual(run["succeeded"], 0)
        self.assertEqual(run["error_type"], "RuntimeError")
        self.assertEqual(run["error_message"], "gmail down")


class SleepMathTest(unittest.TestCase):
    def test_seconds_until_next_cycle(self):
        f = main.seconds_until_next_cycle
        self.assertEqual(f(1800, 0), 1800)
        self.assertEqual(f(1800, 60), 1740)
        self.assertEqual(f(1800, 2000), 1600)  # overran: skip to the next boundary


if __name__ == "__main__":
    unittest.main()
