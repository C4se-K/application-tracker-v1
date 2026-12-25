"""Local single-page viewer for application tickets.

Run from the repo root::

    python -m tracker.web                 # the real database from config.json
    python -m tracker.web --db demo.db    # e.g. the demo data from scripts.seed_demo

Then open http://127.0.0.1:5000. The site only reads from the database and only
listens on this computer (127.0.0.1).
"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from flask import Flask, abort, g, jsonify, render_template

from . import db


def gmail_url(message_id: str | None, account_email: str | None) -> str | None:
    """Link that opens one Gmail message (in any folder) in the browser."""
    if not message_id:
        return None
    fragment = f"#all/{quote(message_id)}"
    if account_email:
        return f"https://mail.google.com/mail/?authuser={quote(account_email)}{fragment}"
    return f"https://mail.google.com/mail/u/0/{fragment}"


def age_days(first_created_utc: str, now: datetime | None = None) -> int:
    created = datetime.fromisoformat(first_created_utc)
    return max(0, ((now or datetime.now(timezone.utc)) - created).days)


def create_app(db_path: Path | str | None = None) -> Flask:
    app = Flask(__name__)

    def conn() -> sqlite3.Connection:
        if "conn" not in g:
            g.conn = db.connect(db_path)
        return g.conn

    @app.teardown_appcontext
    def close_conn(_exc):
        c = g.pop("conn", None)
        if c is not None:
            c.close()

    def account_email() -> str | None:
        if "account_email" not in g:
            row = conn().execute(
                "SELECT account_email FROM scrape_runs "
                "WHERE account_email IS NOT NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            g.account_email = row["account_email"] if row else None
        return g.account_email

    def ticket_or_404(ticket_id: int) -> sqlite3.Row:
        row = db.ticket_status(conn(), ticket_id)
        if row is None:
            abort(404)
        return row

    def email_json(row: sqlite3.Row, *, with_text: bool = False) -> dict:
        data = {
            "message_id": row["message_id"],
            "date_utc": row["date_utc"],
            "sender_name": row["sender_name"],
            "sender_address": row["sender_address"],
            "subject": row["subject"],
            "gmail_url": gmail_url(row["message_id"], account_email()),
        }
        if with_text:
            data["text"] = row["text"]
        return data

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/tickets")
    def tickets():
        rows = conn().execute(
            "SELECT id, company, title, current_state FROM ticket_status "
            "ORDER BY COALESCE(last_updated_utc, first_created_utc) DESC, id DESC"
        ).fetchall()
        return jsonify([
            {"id": r["id"], "company": r["company"], "title": r["title"], "state": r["current_state"]}
            for r in rows
        ])

    @app.get("/api/tickets/<int:ticket_id>")
    def ticket(ticket_id: int):
        t = ticket_or_404(ticket_id)
        c = conn()
        latest = c.execute(
            "SELECT * FROM emails WHERE ticket_id = ? "
            "ORDER BY date_utc DESC, rowid DESC LIMIT 1",
            (ticket_id,),
        ).fetchone()
        email_count = c.execute(
            "SELECT COUNT(*) FROM emails WHERE ticket_id = ?", (ticket_id,)
        ).fetchone()[0]
        return jsonify({
            "id": t["id"],
            "company": t["company"],
            "title": t["title"],
            "state": t["current_state"],
            "first_created_utc": t["first_created_utc"],
            "last_updated_utc": t["last_updated_utc"],
            "age_days": age_days(t["first_created_utc"]),
            "email_count": email_count,
            "latest_email": email_json(latest) if latest else None,
        })

    @app.get("/api/tickets/<int:ticket_id>/log")
    def ticket_log(ticket_id: int):
        t = ticket_or_404(ticket_id)
        c = conn()
        first_email = c.execute(
            "SELECT * FROM emails WHERE ticket_id = ? "
            "ORDER BY date_utc ASC, rowid ASC LIMIT 1",
            (ticket_id,),
        ).fetchone()
        entries = [{
            "kind": "created",
            "date_utc": t["first_created_utc"],
            "state": None,
            "cause": "email" if first_email else None,
            "message_id": first_email["message_id"] if first_email else None,
            "sender": _sender(first_email) if first_email else None,
            "subject": first_email["subject"] if first_email else None,
            "gmail_url": gmail_url(first_email["message_id"], account_email()) if first_email else None,
        }]
        rows = c.execute(
            """
            SELECT l.date_utc, l.state, l.cause, l.message_id,
                   e.sender_name, e.sender_address, e.subject
            FROM update_log l LEFT JOIN emails e ON e.message_id = l.message_id
            WHERE l.ticket_id = ?
            ORDER BY l.date_utc ASC, l.id ASC
            """,
            (ticket_id,),
        ).fetchall()
        for r in rows:
            entries.append({
                "kind": "update",
                "date_utc": r["date_utc"],
                "state": r["state"],
                "cause": r["cause"],
                "message_id": r["message_id"],
                "sender": _sender(r) if r["message_id"] else None,
                "subject": r["subject"],
                "gmail_url": gmail_url(r["message_id"], account_email()),
            })
        return jsonify(entries)

    @app.get("/api/tickets/<int:ticket_id>/emails")
    def ticket_emails(ticket_id: int):
        ticket_or_404(ticket_id)
        rows = conn().execute(
            "SELECT * FROM emails WHERE ticket_id = ? ORDER BY date_utc DESC, rowid DESC",
            (ticket_id,),
        ).fetchall()
        return jsonify([email_json(r, with_text=True) for r in rows])

    return app


def _sender(row: sqlite3.Row) -> str | None:
    name, address = row["sender_name"], row["sender_address"]
    if name and address:
        return f"{name} <{address}>"
    return name or address


def main() -> None:
    parser = argparse.ArgumentParser(description="Browse application tickets in the browser.")
    parser.add_argument("--db", help="database file (default: db_path from config.json)")
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()
    app = create_app(args.db)
    print(f"Serving on http://127.0.0.1:{args.port}  (Ctrl+C to stop)")
    app.run(host="127.0.0.1", port=args.port, debug=False)


if __name__ == "__main__":
    main()
