"""Fill a separate demo database with sample tickets, so the web viewer has data.

    python -m scripts.seed_demo                # writes demo.db in the repo root
    python -m scripts.seed_demo --db other.db
    python -m tracker.web --db demo.db         # then browse it

The data is made up (fake companies, senders and Gmail message ids), so the
"Open in Gmail" links won't find real messages. The script refuses to write to
the real database from config.json, and recreates the demo file each run.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tracker import db

DEFAULT_PATH = db.PROJECT_ROOT / "demo.db"


@dataclass
class DemoEmail:
    message_id: str
    thread_id: str
    sender_name: str
    sender_address: str
    subject: str
    received_at: datetime
    body: str


def _is_real_db(path: Path) -> bool:
    try:
        return path.resolve() == db.get_db_path().resolve()
    except (KeyError, OSError, ValueError):
        return False


def seed(path: Path, now: datetime | None = None) -> int:
    """Recreate ``path`` with demo data. Returns the number of tickets."""
    if _is_real_db(path):
        raise ValueError(f"Refusing to write demo data to the real database: {path}")
    path.unlink(missing_ok=True)
    now = now or datetime.now(timezone.utc)
    ago = lambda days, hours=0: now - timedelta(days=days, hours=hours)  # noqa: E731
    conn = db.connect(path)
    n = 0

    def email(mid, thread, name, address, subject, when, body, ticket_id):
        db.add_email(conn, DemoEmail(mid, thread, name, address, subject, when, body), ticket_id=ticket_id)

    try:
        # 1. Applied, interview requested, waiting again after the interview.
        t = db.create_ticket(conn, company="Acme Robotics", title="Backend Engineer", created_at=ago(21))
        email("demo0000000001", "demothread01", "Acme Recruiting", "no-reply@greenhouse.example",
              "Thanks for applying to Acme Robotics", ago(21),
              "Hi,\n\nThanks for applying for the Backend Engineer role. We'll be in touch.\n\nAcme Recruiting", t)
        db.add_update(conn, ticket_id=t, state="waiting", date=ago(21), cause="email", message_id="demo0000000001")
        email("demo0000000002", "demothread01", "Dana Lee", "dana.lee@acme.example",
              "Interview invitation: Backend Engineer", ago(12),
              "Hi,\n\nWe'd love to set up a 45-minute technical interview. Please pick a slot.\n\nDana", t)
        db.add_update(conn, ticket_id=t, state="action_needed", date=ago(12), cause="email", message_id="demo0000000002")
        db.add_update(conn, ticket_id=t, state="waiting", date=ago(8), cause="user")
        n += 1

        # 2. Rejected after an assessment.
        t = db.create_ticket(conn, company="Globex", title="Data Analyst", created_at=ago(30))
        email("demo0000000003", "demothread02", "Globex Careers", "careers@lever.example",
              "Your application to Globex", ago(30), "Thank you for your interest in Globex.", t)
        db.add_update(conn, ticket_id=t, state="waiting", date=ago(30), cause="email", message_id="demo0000000003")
        email("demo0000000004", "demothread02", "Globex Careers", "careers@lever.example",
              "Online assessment for Data Analyst", ago(25),
              "Please complete the online assessment within 5 days.", t)
        db.add_update(conn, ticket_id=t, state="action_needed", date=ago(25), cause="email", message_id="demo0000000004")
        email("demo0000000005", "demothread02", "Globex Careers", "careers@lever.example",
              "Update on your application", ago(3),
              "Unfortunately we have decided to move forward with other candidates.", t)
        db.add_update(conn, ticket_id=t, state="rejected", date=ago(3), cause="email", message_id="demo0000000005")
        n += 1

        # 3. Assessment waiting on me right now.
        t = db.create_ticket(conn, company="Initech", title="Software Developer II", created_at=ago(6))
        email("demo0000000006", "demothread03", "", "jobs@workday.example",
              "Initech: complete your coding assessment", ago(2, 5),
              "Your HackerRank assessment link is below. It expires in 72 hours.", t)
        db.add_update(conn, ticket_id=t, state="action_needed", date=ago(2, 5), cause="email", message_id="demo0000000006")
        n += 1

        # 4. Company and title not known yet; created by hand, no emails.
        t = db.create_ticket(conn, created_at=ago(0, 3))
        db.add_update(conn, ticket_id=t, state="waiting", date=ago(0, 3), cause="user")
        n += 1

        _seed_errors(conn, ago)
    finally:
        conn.close()
    return n


def _raised(exc: Exception) -> Exception:
    """Raise and catch ``exc`` so it carries a real traceback."""
    try:
        raise exc
    except Exception as caught:
        return caught


def _seed_errors(conn, ago) -> None:
    """Demo entries for the error log: one failed scrape, two processing errors."""
    db.record_failure(conn, started_at=ago(5), error=_raised(ConnectionError("Gmail API unreachable (timed out)")),
                      start_history_id=1000, account_email="me@example.com")
    run = db.record_success(conn, started_at=ago(1), start_history_id=1000, latest_history_id=1042,
                            mails_scraped=7, account_email="me@example.com")
    unaudited = db.record_process_error(
        conn, message_id="demo0000000006",
        error=_raised(ValueError("could not find a company name in the message")))
    audited = db.record_process_error(
        conn, message_id="demo0000000099", error=_raised(KeyError("payload")))
    db.link_process_errors(conn, [unaudited, audited], run)
    db.mark_process_error_audited(conn, audited)


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a demo database for the web viewer.")
    parser.add_argument("--db", type=Path, default=DEFAULT_PATH, help=f"output file (default: {DEFAULT_PATH.name})")
    args = parser.parse_args()
    try:
        count = seed(args.db)
    except ValueError as exc:
        sys.exit(str(exc))
    print(f"Wrote {count} demo tickets to {args.db}")
    print(f"Browse with: python -m tracker.web --db {args.db}")
    print("Note: the data is made up, so 'Open in Gmail' links won't find real messages.")


if __name__ == "__main__":
    main()
