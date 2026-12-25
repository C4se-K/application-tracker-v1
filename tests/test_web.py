"""tracker.web JSON API and page, against a temporary database (no network)."""

import re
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
            self.run_ok = db.record_success(conn, started_at=NOW, start_history_id=None,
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
        for marker in ('"log-body"', '"emails-body"', "/log`", "/emails`", "/handled`", '"/api/errors"'):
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
        # Newest first; the ticket's creation is the last (oldest) entry.
        self.assertEqual([e["kind"] for e in log], ["update", "update", "update", "created"])
        dates = [e["date_utc"] for e in log]
        self.assertEqual(dates, sorted(dates, reverse=True))
        self.assertEqual([e["state"] for e in log[:3]], ["waiting", "action_needed", "waiting"])
        self.assertEqual(log[0]["cause"], "user")
        self.assertIsNone(log[0]["gmail_url"])
        self.assertEqual(log[1]["sender"], "Acme HR <hr@acme.example>")
        self.assertEqual(log[1]["subject"], "Interview invite")
        created = log[-1]
        self.assertEqual(created["message_id"], "m1")  # earliest email
        self.assertEqual(created["gmail_url"], "https://mail.google.com/mail/?authuser=me%40example.com#all/m1")

        no_email = self.get(f"/api/tickets/{self.b}/log")
        self.assertEqual(no_email[-1]["kind"], "created")
        self.assertIsNone(no_email[-1]["gmail_url"])
        self.assertEqual(self.client.get("/api/tickets/999/log").status_code, 404)

    def test_emails(self):
        emails = self.get(f"/api/tickets/{self.a}/emails")
        self.assertEqual([e["message_id"] for e in emails], ["m2", "m1"])  # newest first
        self.assertEqual(emails[0]["text"], "body m2")
        self.assertTrue(emails[0]["gmail_url"].endswith("#all/m2"))
        self.assertEqual(self.get(f"/api/tickets/{self.b}/emails"), [])
        self.assertEqual(self.client.get("/api/tickets/999/emails").status_code, 404)

    def test_page_has_sort_control_and_versioned_assets(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="sort"', html)
        self.assertRegex(html, r'src="/static/app\.js\?v=\d+"')
        self.assertRegex(html, r'href="/static/app\.css\?v=\d+"')

    def test_sort_controls_in_ribbon_below_title(self):
        html = self.client.get("/").get_data(as_text=True)
        title, ribbon, layout = (html.index(s) for s in ('class="topbar"', 'class="ribbon"', 'class="layout'))
        self.assertLess(title, ribbon)
        self.assertLess(ribbon, layout)
        ribbon_html = html[ribbon:layout]
        self.assertIn('id="sort"', ribbon_html)
        toggle = re.search(r"<button[^>]*id=\"sort-order\"[^>]*>", ribbon_html)
        self.assertIsNotNone(toggle)
        self.assertNotIn("hidden", toggle.group(0))  # always visible

    def test_sort_latest_is_default(self):
        default = self.get("/api/tickets")
        self.assertEqual(self.get("/api/tickets?sort=latest"), default)
        self.assertEqual(self.get("/api/tickets?sort="), default)  # empty → default
        self.assertEqual([t["id"] for t in default], [self.b, self.a])

    def test_unknown_sort_or_order_rejected(self):
        response = self.client.get("/api/tickets?sort=bogus")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"error": "unknown sort", "allowed": ["latest", "state"]})
        response = self.client.get("/api/tickets?sort=latest&order=sideways")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"error": "unknown order", "allowed": ["asc", "desc"]})

    def test_sort_options_endpoint(self):
        sorts = self.get("/api/sorts")
        self.assertEqual(sorts["default"], "latest")
        self.assertEqual(sorts["options"], [
            {"key": "latest", "label": "Latest updated", "default_order": "desc",
             "asc_label": "Oldest first", "desc_label": "Newest first"},
            {"key": "state", "label": "State", "default_order": "asc",
             "asc_label": "Action needed first", "desc_label": "Rejected first"},
        ])

    def test_latest_toggle(self):
        ids = lambda url: [t["id"] for t in self.get(url)]  # noqa: E731
        self.assertEqual(ids("/api/tickets?sort=latest&order=desc"), [self.b, self.a])
        self.assertEqual(ids("/api/tickets?sort=latest"), [self.b, self.a])  # default: desc
        self.assertEqual(ids("/api/tickets?sort=latest&order=asc"), [self.a, self.b])

    def test_state_sort_and_toggle(self):
        conn = db.connect(self.path)
        try:
            c = db.create_ticket(conn, company="Initech", created_at=NOW - timedelta(days=3))
            db.add_update(conn, ticket_id=c, state="action_needed", date=NOW - timedelta(days=3), cause="user")
            # Two waiting tickets: the more recently updated one comes first in both directions.
            w = db.create_ticket(conn, company="Hooli", created_at=NOW - timedelta(days=5))
            db.add_update(conn, ticket_id=w, state="waiting", date=NOW - timedelta(hours=3), cause="user")
            none = db.create_ticket(conn, company="No updates", created_at=NOW)
        finally:
            conn.close()
        # a = waiting (updated 1 day ago), b = rejected
        ids = lambda url: [t["id"] for t in self.get(url)]  # noqa: E731
        expected_asc = [c, w, self.a, self.b, none]
        self.assertEqual(ids("/api/tickets?sort=state"), expected_asc)  # default: asc
        self.assertEqual(ids("/api/tickets?sort=state&order=asc"), expected_asc)
        # Flipped: rejected first; no-updates still last; ties still newest first.
        self.assertEqual(ids("/api/tickets?sort=state&order=desc"), [self.b, w, self.a, c, none])

    def test_sort_tickets_sql(self):
        self.assertIn("DESC", web.sort_tickets_sql("latest"))
        self.assertNotIn("{dir}", web.sort_tickets_sql("state", "desc"))
        self.assertTrue(web.sort_tickets_sql("latest", "asc").startswith(
            "COALESCE(last_updated_utc, first_created_utc) ASC"))
        with self.assertRaises(ValueError):
            web.sort_tickets_sql("id; DROP TABLE tickets")
        with self.assertRaises(ValueError):
            web.sort_tickets_sql("latest", "ASC; DROP TABLE tickets")

    def test_new_sort_is_one_registry_entry(self):
        oldest = web.SortOption("Created", "first_created_utc {dir}, id {dir}",
                                default_order="asc", asc_label="Oldest first", desc_label="Newest first")
        with mock.patch.object(web, "SORTS", dict(web.SORTS, created=oldest)):
            self.assertEqual([t["id"] for t in self.get("/api/tickets?sort=created")], [self.a, self.b])
            self.assertEqual([t["id"] for t in self.get("/api/tickets?sort=created&order=desc")], [self.b, self.a])
            keys = [o["key"] for o in self.get("/api/sorts")["options"]]
            self.assertEqual(keys, ["latest", "state", "created"])

    def test_mark_handled(self):
        conn = db.connect(self.path)
        try:
            c = db.create_ticket(conn, company="Initech", created_at=NOW - timedelta(days=3))
            db.add_update(conn, ticket_id=c, state="action_needed", date=NOW - timedelta(days=3), cause="user")
        finally:
            conn.close()
        url = f"/api/tickets/{c}/handled"

        # Not JSON (e.g. a cross-site form post): refused, nothing logged.
        self.assertEqual(self.client.post(url, data={"x": "1"}).status_code, 415)
        self.assertEqual(len(self.get(f"/api/tickets/{c}/log")), 2)

        response = self.client.post(url, json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"id": c, "state": "waiting"})
        self.assertEqual(self.get(f"/api/tickets/{c}")["state"], "waiting")
        newest = self.get(f"/api/tickets/{c}/log")[0]
        self.assertEqual((newest["state"], newest["cause"]), ("waiting", "user"))

        self.assertEqual(self.client.post(url, json={}).status_code, 409)  # already handled
        self.assertEqual(self.client.post(f"/api/tickets/{self.a}/handled", json={}).status_code, 409)
        self.assertEqual(self.client.post("/api/tickets/999/handled", json={}).status_code, 404)
        self.assertEqual(len(self.get(f"/api/tickets/{c}/log")), 3)

    def add_errors(self):
        """A failed scrape run (oldest), a processing error for email m2, an audited one (newest)."""
        conn = db.connect(self.path)
        try:
            with mock.patch("tracker.db._utc_now", return_value=NOW - timedelta(days=2)):
                failed = db.record_failure(conn, started_at=NOW - timedelta(days=2),
                                           error=ConnectionError("Gmail down"), start_history_id=1)
            try:
                raise ValueError("no company\nsecond line")
            except ValueError as exc:
                with mock.patch("tracker.db._utc_now", return_value=NOW - timedelta(hours=5)):
                    linked = db.record_process_error(conn, message_id="m2", error=exc)
            with mock.patch("tracker.db._utc_now", return_value=NOW - timedelta(hours=1)):
                audited = db.record_process_error(conn, message_id="unknown", error="bad payload")
            db.link_process_errors(conn, [linked], self.run_ok)
            db.mark_process_error_audited(conn, audited)
        finally:
            conn.close()
        return failed, linked, audited

    def test_error_list(self):
        self.assertEqual(self.get("/api/errors"), [])
        failed, linked, audited = self.add_errors()
        errors = self.get("/api/errors")
        self.assertEqual([(e["kind"], e["id"]) for e in errors],
                         [("process", audited), ("process", linked), ("scrape", failed)])  # newest first
        self.assertEqual([e["audited"] for e in errors], [True, False, None])
        self.assertEqual(errors[1]["error_type"], "ValueError")
        self.assertEqual(errors[2]["error_message"], "Gmail down")

    def test_process_error_detail(self):
        _, linked, audited = self.add_errors()
        e = self.get(f"/api/errors/process/{linked}")
        self.assertEqual(e["message_id"], "m2")
        self.assertIn("Traceback", e["traceback"])
        self.assertFalse(e["audited"])
        self.assertEqual(e["email"]["ticket_id"], self.a)
        self.assertEqual(e["email"]["subject"], "Interview invite")
        self.assertEqual(e["email"]["sender"], "Acme HR <hr@acme.example>")
        self.assertEqual(e["scrape_run"], {"id": self.run_ok, "started_at_utc": NOW.isoformat(), "succeeded": True})
        self.assertTrue(e["gmail_url"].endswith("#all/m2"))

        other = self.get(f"/api/errors/process/{audited}")
        self.assertTrue(other["audited"])
        self.assertIsNone(other["email"])
        self.assertIsNone(other["scrape_run"])
        self.assertIsNone(other["traceback"])
        self.assertEqual(self.client.get("/api/errors/process/999").status_code, 404)

    def test_scrape_error_detail(self):
        failed, _, _ = self.add_errors()
        e = self.get(f"/api/errors/scrape/{failed}")
        self.assertEqual((e["error_type"], e["error_message"]), ("ConnectionError", "Gmail down"))
        self.assertFalse(e["succeeded"])
        self.assertEqual(e["start_history_id"], 1)
        self.assertEqual(e["process_error_count"], 0)
        self.assertEqual(self.client.get(f"/api/errors/scrape/{self.run_ok}").status_code, 404)  # succeeded
        self.assertEqual(self.client.get("/api/errors/scrape/999").status_code, 404)

    def test_view_tabs_in_ribbon(self):
        html = self.client.get("/").get_data(as_text=True)
        ribbon_html = html[html.index('class="ribbon"'):html.index('class="layout')]
        tabs = re.findall(r'data-view="(\w+)"', ribbon_html)
        self.assertEqual(tabs, ["tickets", "errors", "review"])
        self.assertLess(ribbon_html.index('id="sort"'), ribbon_html.index('data-view="tickets"'))  # right of sorting
        for view in ("view-tickets", "view-errors", "view-review"):
            self.assertIn(f'id="{view}"', html)
        for list_id in ('id="error-list"', 'id="error-detail"'):
            self.assertIn(list_id, html)
        review = html[html.index('id="view-review"'):]
        self.assertIn("under construction", review)
        self.assertIn('class="list-pane"', review)
        self.assertIn('class="detail-pane"', review)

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
            kinds = {(e["kind"], e["audited"]) for e in client.get("/api/errors").get_json()}
            self.assertEqual(kinds, {("scrape", None), ("process", False), ("process", True)})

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
