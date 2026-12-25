"""Fetch every Gmail message added since the last successful scrape.

``sync()`` signs in with the credential/token paths from config.json (via
login.py), reads the last successful history ID from the database (via db.py)
and returns a ``SyncResult``: the full-format messages plus the values main.py
needs to log the run in ``scrape_runs``.

Spam, trash and sent mail are included; drafts are not.

If the last history ID cannot be read, there is no previous run, or Gmail
rejects the ID (e.g. it is too old), the newest ``fallback_email_count``
messages (config.json) are scraped instead. Every other error is raised to the
caller.

Typical use from main.py::

    from tracker import db, sync

    conn = db.connect()
    result = sync.sync(conn)
    with db.track_scrape(conn, start_history_id=result.start_history_id,
                         account_email=result.account_email) as run:
        ...  # process result.messages
        run.mails_scraped = result.mails_scraped
        run.latest_history_id = result.latest_history_id
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from . import db
from .login import get_credentials

USER_ID = "me"
MAX_PAGE_SIZE = 500  # Gmail's limit for messages.list / history.list
# Retries for rate-limit (403 rateLimitExceeded, 429) and 5xx errors; the Google client
# backs off exponentially (~1, 2, 4 ... 64 s), enough to outlast the per-minute quota.
NUM_RETRIES = 7


@dataclass
class SyncResult:
    """Messages scraped in one sync, plus the fields for ``scrape_runs``."""

    messages: list[dict]  # full-format Gmail message resources, oldest first
    account_email: str
    start_history_id: int | None  # history ID synced from; None if fallback was used
    latest_history_id: int  # store as scrape_runs.latest_history_id
    used_fallback: bool
    fallback_reason: str | None = None

    @property
    def mails_scraped(self) -> int:
        return len(self.messages)


def _status(exc: HttpError) -> int | None:
    return getattr(exc.resp, "status", None)


def _last_history_id(conn: sqlite3.Connection | None) -> int | None:
    """Last successful history ID from the database (may raise)."""
    if conn is not None:
        return db.last_successful_history_id(conn)
    own_conn = db.connect()
    try:
        return db.last_successful_history_id(own_conn)
    finally:
        own_conn.close()


def _ids_since(service, start_history_id: int) -> tuple[list[str], int]:
    """IDs of messages added since ``start_history_id``, and the mailbox's current history ID.

    Raises HttpError (status 404) if Gmail rejects the start ID.
    """
    ids: dict[str, None] = {}  # ordered set
    latest = start_history_id
    page_token = None
    while True:
        response = (
            service.users()
            .history()
            .list(
                userId=USER_ID,
                startHistoryId=start_history_id,
                historyTypes=["messageAdded"],
                maxResults=MAX_PAGE_SIZE,
                pageToken=page_token,
            )
            .execute()
        )
        for record in response.get("history", []):
            for added in record.get("messagesAdded", []):
                ids[added["message"]["id"]] = None
        latest = int(response.get("historyId", latest))
        page_token = response.get("nextPageToken")
        if not page_token:
            return list(ids), latest


def _newest_ids(service, count: int) -> list[str]:
    """IDs of the newest ``count`` messages, spam and trash included, drafts excluded."""
    ids: list[str] = []
    page_token = None
    while len(ids) < count:
        response = (
            service.users()
            .messages()
            .list(
                userId=USER_ID,
                includeSpamTrash=True,
                q="-in:drafts",
                maxResults=min(MAX_PAGE_SIZE, count - len(ids)),
                pageToken=page_token,
            )
            .execute()
        )
        ids.extend(m["id"] for m in response.get("messages", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return ids[:count]


def _fetch_full(service, message_ids: list[str]) -> list[dict]:
    """Full-format messages for the given IDs, drafts and since-deleted messages skipped."""
    messages = []
    for message_id in message_ids:
        try:
            message = (
                service.users()
                .messages()
                .get(userId=USER_ID, id=message_id, format="full")
                .execute(num_retries=NUM_RETRIES)
            )
        except HttpError as exc:
            if _status(exc) == 404:  # deleted between listing and fetching
                continue
            raise
        if "DRAFT" in message.get("labelIds", []):
            continue
        messages.append(message)
    messages.sort(key=lambda m: int(m.get("internalDate", 0)))
    return messages


def sync(conn: sqlite3.Connection | None = None) -> SyncResult:
    """Scrape all mail since the last successful run (or the newest N as a fallback).

    ``conn`` is the database to read the last history ID from; if omitted, the
    database from config.json is opened and closed again. Nothing is written to it.
    """
    fallback_count = int(db.load_config()["fallback_email_count"])
    if fallback_count <= 0:
        raise ValueError(f"fallback_email_count must be positive, got {fallback_count}")

    creds = get_credentials()
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)

    profile = service.users().getProfile(userId=USER_ID).execute()
    account_email = profile["emailAddress"]
    # Taken before listing, so mail arriving mid-scrape is picked up next run.
    snapshot_history_id = int(profile["historyId"])

    try:
        start_history_id = _last_history_id(conn)
        fallback_reason = None if start_history_id is not None else "no previous run"
    except Exception as exc:
        start_history_id = None
        fallback_reason = f"history ID lookup failed: {type(exc).__name__}: {exc}"

    if start_history_id is not None:
        try:
            ids, latest_history_id = _ids_since(service, start_history_id)
        except HttpError as exc:
            if _status(exc) != 404:
                raise
            fallback_reason = f"history ID {start_history_id} rejected by Gmail: {exc}"
        else:
            return SyncResult(
                messages=_fetch_full(service, ids),
                account_email=account_email,
                start_history_id=start_history_id,
                latest_history_id=latest_history_id,
                used_fallback=False,
            )

    ids = _newest_ids(service, fallback_count)
    return SyncResult(
        messages=_fetch_full(service, ids),
        account_email=account_email,
        start_history_id=None,
        latest_history_id=snapshot_history_id,
        used_fallback=True,
        fallback_reason=fallback_reason,
    )
