"""SQLite storage: Gmail scrape runs, per-email processing errors, and job
application tickets (tickets, their update_log history, and their emails).

A ticket's current state and last-updated time are not stored on the ticket;
they come from its newest update_log row (see the ``ticket_status`` view).

The database path comes from ``db_path`` in config.json (project root).
Environment variables such as %APPDATA% in the path are expanded.

Typical use from a scraper::

    import db

    conn = db.connect()
    start = db.last_successful_history_id(conn)
    with db.track_scrape(conn, start_history_id=start, account_email=email) as run:
        for msg in fetch_messages_since(start):
            ...
            run.mails_scraped += 1
        run.latest_history_id = newest_history_id
"""

from __future__ import annotations

import json
import os
import sqlite3
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Protocol

PROJECT_ROOT = Path(__file__).resolve().parent.parent  # repo root (this file is in tracker/)
CONFIG_PATH = PROJECT_ROOT / "config.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS scrape_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at_utc    TEXT    NOT NULL,
    finished_at_utc   TEXT    NOT NULL,
    duration_ms       INTEGER NOT NULL,
    succeeded         INTEGER NOT NULL CHECK (succeeded IN (0, 1)),
    account_email     TEXT,
    start_history_id  INTEGER,
    latest_history_id INTEGER,
    mails_scraped     INTEGER NOT NULL DEFAULT 0,
    error_type        TEXT,
    error_message     TEXT,
    CHECK (
        (succeeded = 1 AND error_message IS NULL)
        OR (succeeded = 0 AND error_message IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_scrape_runs_succeeded_id
    ON scrape_runs (succeeded, id);

CREATE TABLE IF NOT EXISTS process_errors (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at_utc TEXT    NOT NULL,
    scrape_run_id   INTEGER REFERENCES scrape_runs (id),
    message_id      TEXT    NOT NULL,
    error_type      TEXT,
    error_message   TEXT    NOT NULL,
    traceback       TEXT,
    audited         INTEGER NOT NULL DEFAULT 0 CHECK (audited IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_process_errors_audited_id
    ON process_errors (audited, id);

CREATE TABLE IF NOT EXISTS tickets (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    company           TEXT,
    title             TEXT,
    first_created_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS emails (
    message_id     TEXT PRIMARY KEY,
    thread_id      TEXT NOT NULL,
    sender_name    TEXT,
    sender_address TEXT NOT NULL,
    subject        TEXT NOT NULL DEFAULT '',
    date_utc       TEXT NOT NULL,
    text           TEXT NOT NULL DEFAULT '',
    ticket_id      INTEGER REFERENCES tickets (id)
);
CREATE INDEX IF NOT EXISTS idx_emails_ticket ON emails (ticket_id);
CREATE INDEX IF NOT EXISTS idx_emails_thread ON emails (thread_id);

CREATE TABLE IF NOT EXISTS update_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id  INTEGER NOT NULL REFERENCES tickets (id),
    state      TEXT    NOT NULL,
    date_utc   TEXT    NOT NULL,
    cause      TEXT    NOT NULL CHECK (cause IN ('email', 'user')),
    message_id TEXT    REFERENCES emails (message_id),
    CHECK (
        (cause = 'email' AND message_id IS NOT NULL)
        OR (cause = 'user' AND message_id IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_update_log_ticket_date
    ON update_log (ticket_id, date_utc, id);

CREATE VIEW IF NOT EXISTS ticket_status AS
SELECT t.id, t.company, t.title, t.first_created_utc,
       l.state    AS current_state,
       l.date_utc AS last_updated_utc
FROM tickets t
LEFT JOIN (
    SELECT ticket_id, state, date_utc,
           ROW_NUMBER() OVER (
               PARTITION BY ticket_id ORDER BY date_utc DESC, id DESC
           ) AS rn
    FROM update_log
) l ON l.ticket_id = t.id AND l.rn = 1;
"""


class TicketState(str, Enum):
    """Allowed ``update_log.state`` values (checked here, not by SQLite)."""

    WAITING = "waiting"  # applied, or did my part; waiting to hear back
    ACTION_NEEDED = "action_needed"  # an interview or assessment needs me
    REJECTED = "rejected"


CAUSES = ("email", "user")


def load_config(path: Path = CONFIG_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def get_db_path(config_path: Path = CONFIG_PATH) -> Path:
    """Return the expanded database path, creating its parent directory."""
    raw = load_config(config_path)["db_path"]
    path = Path(os.path.expandvars(os.path.expanduser(raw)))
    if "%" in str(path) or "$" in str(path):
        raise ValueError(f"Unexpanded environment variable in db_path: {raw}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open the database (path from config.json unless given) and ensure the schema."""
    conn = sqlite3.connect(db_path if db_path is not None else get_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    init_db(conn)
    return conn


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_int(history_id: int | str | None) -> int | None:
    return None if history_id is None else int(history_id)


def _insert(
    conn: sqlite3.Connection,
    *,
    started_at: datetime,
    succeeded: bool,
    start_history_id: int | str | None,
    latest_history_id: int | str | None,
    mails_scraped: int,
    account_email: str | None,
    error_type: str | None = None,
    error_message: str | None = None,
) -> int:
    finished_at = _utc_now()
    if started_at.tzinfo is None:
        raise ValueError("started_at must be timezone-aware (UTC)")
    duration_ms = int((finished_at - started_at).total_seconds() * 1000)
    with conn:
        cur = conn.execute(
            """
            INSERT INTO scrape_runs (
                started_at_utc, finished_at_utc, duration_ms, succeeded,
                account_email, start_history_id, latest_history_id,
                mails_scraped, error_type, error_message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                started_at.astimezone(timezone.utc).isoformat(),
                finished_at.isoformat(),
                duration_ms,
                int(succeeded),
                account_email,
                _to_int(start_history_id),
                _to_int(latest_history_id),
                mails_scraped,
                error_type,
                error_message,
            ),
        )
    return cur.lastrowid


def record_success(
    conn: sqlite3.Connection,
    *,
    started_at: datetime,
    start_history_id: int | str | None,
    latest_history_id: int | str,
    mails_scraped: int,
    account_email: str | None = None,
) -> int:
    """Log a successful scrape. Returns the new row id."""
    return _insert(
        conn,
        started_at=started_at,
        succeeded=True,
        start_history_id=start_history_id,
        latest_history_id=latest_history_id,
        mails_scraped=mails_scraped,
        account_email=account_email,
    )


def record_failure(
    conn: sqlite3.Connection,
    *,
    started_at: datetime,
    error: BaseException | str,
    start_history_id: int | str | None = None,
    latest_history_id: int | str | None = None,
    mails_scraped: int = 0,
    account_email: str | None = None,
) -> int:
    """Log a failed scrape with its error. Returns the new row id."""
    if isinstance(error, BaseException):
        error_type = type(error).__name__
        error_message = str(error) or error_type
    else:
        error_type = None
        error_message = error or "unknown error"
    return _insert(
        conn,
        started_at=started_at,
        succeeded=False,
        start_history_id=start_history_id,
        latest_history_id=latest_history_id,
        mails_scraped=mails_scraped,
        account_email=account_email,
        error_type=error_type,
        error_message=error_message,
    )


def last_successful_history_id(conn: sqlite3.Connection) -> int | None:
    """Latest history ID from the most recent successful run, or None."""
    row = conn.execute(
        "SELECT latest_history_id FROM scrape_runs "
        "WHERE succeeded = 1 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return None if row is None else row["latest_history_id"]


def record_process_error(
    conn: sqlite3.Connection,
    *,
    message_id: str,
    error: BaseException | str,
    scrape_run_id: int | None = None,
) -> int:
    """Log an error raised while processing one email (unaudited). Returns the new row id."""
    if isinstance(error, BaseException):
        error_type = type(error).__name__
        error_message = str(error) or error_type
        tb = "".join(traceback.format_exception(error))
    else:
        error_type = None
        error_message = error or "unknown error"
        tb = None
    with conn:
        cur = conn.execute(
            """
            INSERT INTO process_errors (
                occurred_at_utc, scrape_run_id, message_id,
                error_type, error_message, traceback
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (_utc_now().isoformat(), scrape_run_id, message_id, error_type, error_message, tb),
        )
    return cur.lastrowid


def link_process_errors(
    conn: sqlite3.Connection, error_ids: list[int], scrape_run_id: int | None
) -> None:
    """Attach already-logged process errors to the scrape run they belong to."""
    if not error_ids or scrape_run_id is None:
        return
    with conn:
        conn.executemany(
            "UPDATE process_errors SET scrape_run_id = ? WHERE id = ?",
            [(scrape_run_id, error_id) for error_id in error_ids],
        )


def unaudited_process_errors(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """All process errors not yet marked audited, oldest first."""
    return conn.execute(
        "SELECT * FROM process_errors WHERE audited = 0 ORDER BY id"
    ).fetchall()


def mark_process_error_audited(conn: sqlite3.Connection, error_id: int) -> None:
    with conn:
        conn.execute("UPDATE process_errors SET audited = 1 WHERE id = ?", (error_id,))


# --- tickets -----------------------------------------------------------------

class EmailLike(Protocol):
    """The ParsedEmail fields stored in ``emails`` (see tracker.process)."""

    message_id: str
    thread_id: str
    sender_name: str
    sender_address: str
    subject: str
    received_at: datetime
    body: str


def _utc_text(moment: datetime, name: str) -> str:
    if moment.tzinfo is None:
        raise ValueError(f"{name} must be timezone-aware (UTC)")
    return moment.astimezone(timezone.utc).isoformat()


def create_ticket(
    conn: sqlite3.Connection,
    *,
    company: str | None = None,
    title: str | None = None,
    created_at: datetime | None = None,
) -> int:
    """Create a ticket (company and title may be empty for now). Returns its id."""
    created = _utc_text(created_at or _utc_now(), "created_at")
    with conn:
        cur = conn.execute(
            "INSERT INTO tickets (company, title, first_created_utc) VALUES (?, ?, ?)",
            (company or None, title or None, created),
        )
    return cur.lastrowid


def add_email(
    conn: sqlite3.Connection, email: EmailLike, *, ticket_id: int | None = None
) -> None:
    """Store a parsed email, optionally attached to a ticket."""
    with conn:
        conn.execute(
            """
            INSERT INTO emails (
                message_id, thread_id, sender_name, sender_address,
                subject, date_utc, text, ticket_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                email.message_id,
                email.thread_id,
                email.sender_name or None,
                email.sender_address,
                email.subject or "",
                _utc_text(email.received_at, "received_at"),
                email.body or "",
                ticket_id,
            ),
        )


def add_update(
    conn: sqlite3.Connection,
    *,
    ticket_id: int,
    state: TicketState | str,
    date: datetime,
    cause: str,
    message_id: str | None = None,
) -> int:
    """Append a state change to a ticket's update_log. Returns the new row id.

    ``cause`` is "email" (``message_id`` required, the email must already be
    stored) or "user" (no ``message_id``).
    """
    state = TicketState(state)  # ValueError for an unknown state
    if cause not in CAUSES:
        raise ValueError(f"cause must be one of {CAUSES}, got {cause!r}")
    if cause == "email" and not message_id:
        raise ValueError("cause 'email' needs a message_id")
    if cause == "user" and message_id:
        raise ValueError("cause 'user' must not have a message_id")
    with conn:
        cur = conn.execute(
            """
            INSERT INTO update_log (ticket_id, state, date_utc, cause, message_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (ticket_id, state.value, _utc_text(date, "date"), cause, message_id),
        )
    return cur.lastrowid


def ticket_status(conn: sqlite3.Connection, ticket_id: int) -> sqlite3.Row | None:
    """The ticket with its current_state and last_updated_utc (from its newest log row)."""
    return conn.execute(
        "SELECT * FROM ticket_status WHERE id = ?", (ticket_id,)
    ).fetchone()


@dataclass
class ScrapeRun:
    """Mutable progress of a scrape; update it inside ``track_scrape``."""

    start_history_id: int | str | None
    account_email: str | None = None
    latest_history_id: int | str | None = None
    mails_scraped: int = 0
    started_at: datetime = field(default_factory=_utc_now)
    row_id: int | None = None


@contextmanager
def track_scrape(
    conn: sqlite3.Connection,
    start_history_id: int | str | None = None,
    account_email: str | None = None,
) -> Iterator[ScrapeRun]:
    """Record the run as a success on normal exit, or a failure (then re-raise) on error."""
    run = ScrapeRun(start_history_id=start_history_id, account_email=account_email)
    try:
        yield run
    except BaseException as exc:
        run.row_id = record_failure(
            conn,
            started_at=run.started_at,
            error=exc,
            start_history_id=run.start_history_id,
            latest_history_id=run.latest_history_id,
            mails_scraped=run.mails_scraped,
            account_email=run.account_email,
        )
        raise
    if run.latest_history_id is None:
        run.row_id = record_failure(
            conn,
            started_at=run.started_at,
            error="Scrape finished without setting latest_history_id",
            start_history_id=run.start_history_id,
            mails_scraped=run.mails_scraped,
            account_email=run.account_email,
        )
        return
    run.row_id = record_success(
        conn,
        started_at=run.started_at,
        start_history_id=run.start_history_id,
        latest_history_id=run.latest_history_id,
        mails_scraped=run.mails_scraped,
        account_email=run.account_email,
    )
