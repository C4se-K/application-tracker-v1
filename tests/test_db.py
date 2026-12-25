"""tracker.db: tickets, emails, update_log and the ticket_status view (in-memory DB)."""

import sqlite3
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from tracker import db

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


@dataclass
class FakeEmail:
    message_id: str = "msg1"
    thread_id: str = "thr1"
    sender_name: str = "Acme Recruiting"
    sender_address: str = "no-reply@jobs.example.com"
    subject: str = "Thanks for applying"
    received_at: datetime = T0
    body: str = "We received your application."


class TicketTablesTest(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)

    def test_schema_and_foreign_keys(self):
        names = {
            r["name"]
            for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
        }
        self.assertTrue({"tickets", "emails", "update_log", "ticket_status"} <= names)
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_create_ticket(self):
        ticket_id = db.create_ticket(self.conn)
        row = self.conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        self.assertIsNone(row["company"])
        self.assertIsNone(row["title"])
        self.assertTrue(row["first_created_utc"].endswith("+00:00"))

        local = datetime(2026, 12, 1, 4, 0, tzinfo=timezone(timedelta(hours=-5)))
        ticket_id = db.create_ticket(self.conn, company="Acme", title="Engineer", created_at=local)
        row = self.conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        self.assertEqual((row["company"], row["title"]), ("Acme", "Engineer"))
        self.assertEqual(row["first_created_utc"], "2026-12-01T09:00:00+00:00")

    def test_naive_datetime_rejected(self):
        with self.assertRaises(ValueError):
            db.create_ticket(self.conn, created_at=datetime(2026, 12, 1))

    def test_add_email(self):
        ticket_id = db.create_ticket(self.conn)
        db.add_email(self.conn, FakeEmail(), ticket_id=ticket_id)
        db.add_email(self.conn, FakeEmail(message_id="msg2", sender_name=""))  # no ticket
        rows = {r["message_id"]: r for r in self.conn.execute("SELECT * FROM emails")}
        self.assertEqual(rows["msg1"]["sender_name"], "Acme Recruiting")
        self.assertEqual(rows["msg1"]["sender_address"], "no-reply@jobs.example.com")
        self.assertEqual(rows["msg1"]["ticket_id"], ticket_id)
        self.assertEqual(rows["msg1"]["date_utc"], "2026-12-01T09:00:00+00:00")
        self.assertEqual(rows["msg1"]["text"], "We received your application.")
        self.assertIsNone(rows["msg2"]["sender_name"])
        self.assertIsNone(rows["msg2"]["ticket_id"])

    def test_add_email_unknown_ticket_rejected(self):
        with self.assertRaises(sqlite3.IntegrityError):
            db.add_email(self.conn, FakeEmail(), ticket_id=999)

    def test_add_update_validation(self):
        ticket_id = db.create_ticket(self.conn)
        with self.assertRaises(ValueError):
            db.add_update(self.conn, ticket_id=ticket_id, state="offer", date=T0, cause="user")
        with self.assertRaises(ValueError):
            db.add_update(self.conn, ticket_id=ticket_id, state="waiting", date=T0, cause="email")
        with self.assertRaises(ValueError):
            db.add_update(self.conn, ticket_id=ticket_id, state="waiting", date=T0,
                          cause="user", message_id="msg1")
        with self.assertRaises(ValueError):
            db.add_update(self.conn, ticket_id=ticket_id, state="waiting", date=T0, cause="robot")
        with self.assertRaises(sqlite3.IntegrityError):  # email not stored
            db.add_update(self.conn, ticket_id=ticket_id, state="waiting", date=T0,
                          cause="email", message_id="missing")
        with self.assertRaises(sqlite3.IntegrityError):  # ticket doesn't exist
            db.add_update(self.conn, ticket_id=999, state="waiting", date=T0, cause="user")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM update_log").fetchone()[0], 0)

    def test_ticket_status_uses_newest_log_row(self):
        ticket_id = db.create_ticket(self.conn, company="Acme")
        self.assertIsNone(db.ticket_status(self.conn, ticket_id)["current_state"])

        db.add_email(self.conn, FakeEmail(), ticket_id=ticket_id)
        db.add_update(self.conn, ticket_id=ticket_id, state=db.TicketState.ACTION_NEEDED,
                      date=T0 + timedelta(days=2), cause="user")
        # Inserted later but dated earlier: must not become the current state.
        db.add_update(self.conn, ticket_id=ticket_id, state="waiting", date=T0,
                      cause="email", message_id="msg1")
        status = db.ticket_status(self.conn, ticket_id)
        self.assertEqual(status["current_state"], "action_needed")
        self.assertEqual(status["last_updated_utc"], "2026-12-03T09:00:00+00:00")
        self.assertEqual(status["company"], "Acme")

        # Same date: the later row wins.
        db.add_update(self.conn, ticket_id=ticket_id, state="rejected",
                      date=T0 + timedelta(days=2), cause="user")
        self.assertEqual(db.ticket_status(self.conn, ticket_id)["current_state"], "rejected")

    def test_ticket_status_per_ticket(self):
        a = db.create_ticket(self.conn)
        b = db.create_ticket(self.conn)
        db.add_update(self.conn, ticket_id=a, state="waiting", date=T0, cause="user")
        db.add_update(self.conn, ticket_id=b, state="rejected", date=T0, cause="user")
        self.assertEqual(db.ticket_status(self.conn, a)["current_state"], "waiting")
        self.assertEqual(db.ticket_status(self.conn, b)["current_state"], "rejected")
        self.assertIsNone(db.ticket_status(self.conn, 999))


if __name__ == "__main__":
    unittest.main()
