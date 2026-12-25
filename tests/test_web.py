"""tracker.web JSON API and page, against a temporary database (no network)."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from scripts import seed_demo
from tracker import db, web

NOW = datetime.now(timezone.utc)


class WebTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        conn = db.connect(self.path)
        try:
            db.record_success(conn, started_at=NOW, start_history_id=None,
                              latest_history_id=1, mails_scraped=0, account_email="me@example.com")
            # Ticket A: two emails, newest log row is a user change.
            self.a = db.create_ticket(conn, company="Acme", title="Engineer", created_at=NOW - timedelta(days=10))
            for mid, days, subject in (("m1", 10, "Thanks for applying"), ("m2", 4, "Interview invite")):
                db.add_email(conn, seed_demo.DemoEmail(mid, "th1", "Acme HR", "hr@acme.example",
                                                       subject, NOW - timedelta(days=days), f"body {mid}"),
                             ticket_id=self.a)
            db.add_update(conn, ticket_id=self.a, state="waiting", date=NOW - timedelta(days=10),
                          cause="email", message_id="m1")
            db.add_update(conn, ticket_id=self.a, state="action_needed", date=NOW - timedelta(days=4),
                          cause="email", message_id="m2")
            db.add_update(conn, ticket_id=self.a, state="waiting", date=NOW - timedelta(days=1), cause="user")
            # Ticket B: no company/title, no emails, updated most recently.
            self.b = db.create_ticket(conn, created_at=NOW - timedelta(hours=2))
            db.add_update(conn, ticket_id=self.b, state="rejected", date=NOW - timedelta(hours=1), cause="user")
        finally:
            conn.close()
        self.client = web.create_app(self.path).test_client()

    def get(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        return response.get_json()

    def test_index_page(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="ticket-list"', response.data)
        self.assertIn(b'id="detail"', response.data)
        for asset in ("/static/app.js", "/static/app.css"):
            with self.client.get(asset) as response:
                self.assertEqual(response.status_code, 200, asset)
        with self.client.get("/static/app.js") as response:
            script = response.get_data(as_text=True)
        # The detail view fills the update log and emails boxes inline.
        for marker in ('"log-body"', '"emails-body"', "/log`", "/emails`"):
            self.assertIn(marker, script)

    def test_ticket_list(self):
        tickets = self.get("/api/tickets")
        self.assertEqual([t["id"] for t in tickets], [self.b, self.a])  # newest update first
        self.assertEqual(tickets[1], {"id": self.a, "company": "Acme", "title": "Engineer", "state": "waiting"})
        self.assertEqual(tickets[0]["state"], "rejected")
        self.assertIsNone(tickets[0]["company"])

    def test_ticket_detail(self):
        t = self.get(f"/api/tickets/{self.a}")
        self.assertEqual(t["age_days"], 10)
        self.assertEqual(t["state"], "waiting")
        self.assertEqual(t["email_count"], 2)
        self.assertEqual(t["latest_email"]["subject"], "Interview invite")
        self.assertEqual(t["latest_email"]["sender_name"], "Acme HR")
        self.assertEqual(t["latest_email"]["sender_address"], "hr@acme.example")
        self.assertIsNone(self.get(f"/api/tickets/{self.b}")["latest_email"])
        self.assertEqual(self.client.get("/api/tickets/999").status_code, 404)

    def test_update_log(self):
        log = self.get(f"/api/tickets/{self.a}/log")
        self.assertEqual([e["kind"] for e in log], ["created", "update", "update", "update"])
        created = log[0]
        self.assertEqual(created["message_id"], "m1")  # earliest email
        self.assertEqual(created["gmail_url"], "https://mail.google.com/mail/?authuser=me%40example.com#all/m1")
        self.assertEqual([e["state"] for e in log[1:]], ["waiting", "action_needed", "waiting"])
        self.assertEqual(log[2]["sender"], "Acme HR <hr@acme.example>")
        self.assertEqual(log[2]["subject"], "Interview invite")
        self.assertEqual(log[3]["cause"], "user")
        self.assertIsNone(log[3]["gmail_url"])

        no_email = self.get(f"/api/tickets/{self.b}/log")
        self.assertIsNone(no_email[0]["gmail_url"])
        self.assertEqual(self.client.get("/api/tickets/999/log").status_code, 404)

    def test_emails(self):
        emails = self.get(f"/api/tickets/{self.a}/emails")
        self.assertEqual([e["message_id"] for e in emails], ["m2", "m1"])  # newest first
        self.assertEqual(emails[0]["text"], "body m2")
        self.assertTrue(emails[0]["gmail_url"].endswith("#all/m2"))
        self.assertEqual(self.get(f"/api/tickets/{self.b}/emails"), [])
        self.assertEqual(self.client.get("/api/tickets/999/emails").status_code, 404)

    def test_gmail_url_without_account(self):
        self.assertEqual(web.gmail_url("abc", None), "https://mail.google.com/mail/u/0/#all/abc")
        self.assertIsNone(web.gmail_url(None, "me@example.com"))


class SeedDemoTest(unittest.TestCase):
    def test_seed_creates_demo_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "demo.db"
            self.assertEqual(seed_demo.seed(path), 4)
            client = web.create_app(path).test_client()
            states = {t["state"] for t in client.get("/api/tickets").get_json()}
            self.assertEqual(states, {"waiting", "action_needed", "rejected"})

    def test_refuses_real_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.db"
            real.write_bytes(b"keep me")
            with mock.patch("tracker.db.get_db_path", return_value=real):
                with self.assertRaises(ValueError):
                    seed_demo.seed(real)
            self.assertEqual(real.read_bytes(), b"keep me")


if __name__ == "__main__":
    unittest.main()
