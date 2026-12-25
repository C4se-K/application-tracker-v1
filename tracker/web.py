"""Local single-page viewer for application tickets.

Run from the repo root::

    python -m tracker.web                 # the real database from config.json
    python -m tracker.web --db demo.db    # e.g. the demo data from scripts.seed_demo

Then open http://127.0.0.1:5000. The site only listens on this computer
(127.0.0.1). It reads from the database, with one write: marking an
action-needed ticket as handled (POST /api/tickets/<id>/handled), which logs a
user update back to "waiting".
"""

from __future__ import annotations

import argparse
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from flask import Flask, abort, g, jsonify, render_template, request, url_for

from . import db


# --- sorting -----------------------------------------------------------------
# To add a sort, add one entry to SORTS: /api/sorts, the dropdown and the
# direction toggle pick it up.
#
# ``order_by`` is a fixed ORDER BY clause over the ticket_status view. Its
# ``{dir}`` placeholders are what the toggle flips: they become ASC or DESC,
# and every other part (e.g. "no-updates last", tie-breakers) stays fixed.
# Request input only selects a key and "asc"/"desc"; it never becomes SQL.

ORDERS = ("asc", "desc")

# Workflow order for the "state" sort: what needs me first, settled last.
STATE_ORDER = (db.TicketState.ACTION_NEEDED, db.TicketState.WAITING, db.TicketState.REJECTED)
_STATE_RANK = "CASE current_state {} ELSE {} END".format(
    " ".join(f"WHEN '{s.value}' THEN {i}" for i, s in enumerate(STATE_ORDER)), len(STATE_ORDER)
)
_LAST_UPDATED = "COALESCE(last_updated_utc, first_created_utc)"


@dataclass(frozen=True)
class SortOption:
    label: str  # shown in the sort dropdown
    order_by: str  # ORDER BY clause with {dir} where the toggle applies
    default_order: str  # "asc" or "desc"
    asc_label: str  # toggle text for each direction
    desc_label: str


SORTS: dict[str, SortOption] = {
    "latest": SortOption(
        "Latest updated",
        f"{_LAST_UPDATED} {{dir}}, id {{dir}}",
        default_order="desc",
        asc_label="Oldest first",
        desc_label="Newest first",
    ),
    "state": SortOption(
        "State",
        # Tickets with no updates stay last either way; ties: most recently updated first.
        f"current_state IS NULL, {_STATE_RANK} {{dir}}, {_LAST_UPDATED} DESC, id DESC",
        default_order="asc",
        asc_label="Action needed first",
        desc_label="Rejected first",
    ),
}
DEFAULT_SORT = "latest"


def sort_tickets_sql(key: str, order: str | None = None) -> str:
    """ORDER BY clause for a sort key and direction ("asc"/"desc"; None = the sort's default).

    Raises ValueError for an unknown key or direction.
    """
    try:
        option = SORTS[key]
    except KeyError:
        raise ValueError(f"unknown sort {key!r}; allowed: {', '.join(SORTS)}") from None
    order = order or option.default_order
    if order not in ORDERS:
        raise ValueError(f"unknown order {order!r}; allowed: {', '.join(ORDERS)}")
    return option.order_by.format(dir=order.upper())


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
    # Pick up template edits without a restart, so a new app.js is never served
    # alongside a stale cached page.
    app.config["TEMPLATES_AUTO_RELOAD"] = True

    @app.template_global()
    def static_url(filename: str) -> str:
        """Static URL with the file's mtime, so browsers fetch edited JS/CSS."""
        path = Path(app.static_folder) / filename
        version = int(path.stat().st_mtime) if path.exists() else 0
        return url_for("static", filename=filename, v=version)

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

    @app.get("/api/sorts")
    def sorts():
        return jsonify({
            "default": DEFAULT_SORT,
            "options": [
                {
                    "key": key,
                    "label": option.label,
                    "default_order": option.default_order,
                    "asc_label": option.asc_label,
                    "desc_label": option.desc_label,
                }
                for key, option in SORTS.items()
            ],
        })

    @app.get("/api/tickets")
    def tickets():
        key = request.args.get("sort") or DEFAULT_SORT
        order = request.args.get("order") or None
        if key not in SORTS:
            return jsonify({"error": "unknown sort", "allowed": list(SORTS)}), 400
        if order is not None and order not in ORDERS:
            return jsonify({"error": "unknown order", "allowed": list(ORDERS)}), 400
        order_by = sort_tickets_sql(key, order)
        rows = conn().execute(
            f"SELECT id, company, title, current_state FROM ticket_status ORDER BY {order_by}"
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

    @app.post("/api/tickets/<int:ticket_id>/handled")
    def ticket_handled(ticket_id: int):
        # JSON only: a cross-site form can't send it without a CORS preflight,
        # so other websites can't trigger this on 127.0.0.1.
        if not request.is_json:
            return jsonify({"error": "expected a JSON request"}), 415
        t = ticket_or_404(ticket_id)
        if t["current_state"] != db.TicketState.ACTION_NEEDED.value:
            return jsonify({"error": "ticket is not action needed"}), 409
        db.add_update(
            conn(),
            ticket_id=ticket_id,
            state=db.TicketState.WAITING,
            date=datetime.now(timezone.utc),
            cause="user",
        )
        return jsonify({"id": ticket_id, "state": db.TicketState.WAITING.value})

    @app.get("/api/tickets/<int:ticket_id>/log")
    def ticket_log(ticket_id: int):
        t = ticket_or_404(ticket_id)
        c = conn()
        first_email = c.execute(
            "SELECT * FROM emails WHERE ticket_id = ? "
            "ORDER BY date_utc ASC, rowid ASC LIMIT 1",
            (ticket_id,),
        ).fetchone()
        # Newest first; the ticket's creation is always the last (oldest) entry.
        rows = c.execute(
            """
            SELECT l.date_utc, l.state, l.cause, l.message_id,
                   e.sender_name, e.sender_address, e.subject
            FROM update_log l LEFT JOIN emails e ON e.message_id = l.message_id
            WHERE l.ticket_id = ?
            ORDER BY l.date_utc DESC, l.id DESC
            """,
            (ticket_id,),
        ).fetchall()
        entries = [
            {
                "kind": "update",
                "date_utc": r["date_utc"],
                "state": r["state"],
                "cause": r["cause"],
                "message_id": r["message_id"],
                "sender": _sender(r) if r["message_id"] else None,
                "subject": r["subject"],
                "gmail_url": gmail_url(r["message_id"], account_email()),
            }
            for r in rows
        ]
        entries.append({
            "kind": "created",
            "date_utc": t["first_created_utc"],
            "state": None,
            "cause": "email" if first_email else None,
            "message_id": first_email["message_id"] if first_email else None,
            "sender": _sender(first_email) if first_email else None,
            "subject": first_email["subject"] if first_email else None,
            "gmail_url": gmail_url(first_email["message_id"], account_email()) if first_email else None,
        })
        return jsonify(entries)

    # --- error log ------------------------------------------------------------
    # Two sources: per-email processing errors and failed scrape runs. Their ids
    # overlap, so every entry carries a kind ("process" | "scrape") with its id.

    @app.get("/api/errors")
    def errors():
        c = conn()
        process = [
            {
                "kind": "process",
                "id": r["id"],
                "date_utc": r["occurred_at_utc"],
                "error_type": r["error_type"],
                "error_message": r["error_message"],
                "audited": bool(r["audited"]),
            }
            for r in c.execute("SELECT * FROM process_errors")
        ]
        scrape = [
            {
                "kind": "scrape",
                "id": r["id"],
                "date_utc": r["started_at_utc"],
                "error_type": r["error_type"],
                "error_message": r["error_message"],
                "audited": None,
            }
            for r in c.execute("SELECT * FROM scrape_runs WHERE succeeded = 0")
        ]
        entries = process + scrape
        entries.sort(key=lambda e: (e["date_utc"], e["kind"], e["id"]), reverse=True)
        return jsonify(entries)

    @app.get("/api/errors/process/<int:error_id>")
    def process_error(error_id: int):
        c = conn()
        r = c.execute("SELECT * FROM process_errors WHERE id = ?", (error_id,)).fetchone()
        if r is None:
            abort(404)
        run = None
        if r["scrape_run_id"] is not None:
            run = c.execute(
                "SELECT id, started_at_utc, succeeded FROM scrape_runs WHERE id = ?",
                (r["scrape_run_id"],),
            ).fetchone()
        email = c.execute(
            "SELECT * FROM emails WHERE message_id = ?", (r["message_id"],)
        ).fetchone()
        return jsonify({
            "kind": "process",
            "id": r["id"],
            "occurred_at_utc": r["occurred_at_utc"],
            "message_id": r["message_id"],
            "error_type": r["error_type"],
            "error_message": r["error_message"],
            "traceback": r["traceback"],
            "audited": bool(r["audited"]),
            "scrape_run": {
                "id": run["id"],
                "started_at_utc": run["started_at_utc"],
                "succeeded": bool(run["succeeded"]),
            } if run else None,
            "email": {
                "subject": email["subject"],
                "sender": _sender(email),
                "date_utc": email["date_utc"],
                "ticket_id": email["ticket_id"],
            } if email else None,
            "gmail_url": gmail_url(r["message_id"], account_email()),
        })

    @app.get("/api/errors/scrape/<int:run_id>")
    def scrape_error(run_id: int):
        c = conn()
        r = c.execute(
            "SELECT * FROM scrape_runs WHERE id = ? AND succeeded = 0", (run_id,)
        ).fetchone()
        if r is None:
            abort(404)
        count = c.execute(
            "SELECT COUNT(*) FROM process_errors WHERE scrape_run_id = ?", (run_id,)
        ).fetchone()[0]
        data = {key: r[key] for key in r.keys()}
        data.update(kind="scrape", succeeded=False, process_error_count=count)
        return jsonify(data)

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
