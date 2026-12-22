"""Daemon: every ``loop_interval_seconds`` (config.json), sync Gmail and process new mail.

Each cycle:
1. ``sync.sync()`` fetches every message since the last successful run.
   If it fails, the run is logged as failed in ``scrape_runs`` and the daemon
   sleeps until the next interval.
2. Messages are queued oldest first and passed one at a time to ``process()``.
   An error in one message is logged in ``process_errors`` (unaudited) and the
   batch carries on; the run still counts as successful.
3. The run's metadata is logged in ``scrape_runs``.

Cycles start on a fixed schedule measured from when each cycle starts, so a
cycle's own duration doesn't push the schedule back. If a cycle runs longer than
the interval, the missed slots are skipped.

Run from the repo root with ``python -m tracker.main``; stop with Ctrl+C.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections import deque
from datetime import datetime, timedelta

from . import db
from . import sync
from .process import process

log = logging.getLogger("application-tracker")


def run_cycle(conn: sqlite3.Connection) -> None:
    """Sync once and process every new message. Raises if the sync itself fails."""
    error_ids: list[int] = []
    with db.track_scrape(conn) as run:
        result = sync.sync(conn)
        run.start_history_id = result.start_history_id
        run.account_email = result.account_email
        if result.used_fallback:
            log.info("Fallback scrape of newest messages (%s)", result.fallback_reason)
        log.info("Fetched %d message(s)", result.mails_scraped)

        queue = deque(result.messages)  # already oldest first
        while queue:
            message = queue.popleft()
            message_id = message.get("id", "<unknown>")
            try:
                process(message)
            except Exception as exc:
                log.exception("process() failed for message %s", message_id)
                error_ids.append(
                    db.record_process_error(conn, message_id=message_id, error=exc)
                )

        run.mails_scraped = result.mails_scraped
        run.latest_history_id = result.latest_history_id

    db.link_process_errors(conn, error_ids, run.row_id)
    log.info(
        "Run %s done: %d message(s), %d processing error(s), history ID now %s",
        run.row_id, result.mails_scraped, len(error_ids), result.latest_history_id,
    )


def seconds_until_next_cycle(interval: float, elapsed: float) -> float:
    """Time left until the next interval boundary, counted from the cycle's start."""
    return interval - (elapsed % interval)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    interval = float(db.load_config()["loop_interval_seconds"])
    if interval <= 0:
        raise ValueError("loop_interval_seconds must be positive")

    conn = db.connect()
    log.info("Started; syncing every %g second(s)", interval)
    try:
        while True:
            started = time.monotonic()
            try:
                run_cycle(conn)
            except Exception:
                # track_scrape has already recorded the failed run.
                log.exception("Sync failed; retrying at the next interval")
            delay = seconds_until_next_cycle(interval, time.monotonic() - started)
            wake = datetime.now() + timedelta(seconds=delay)
            log.info("Sleeping until %s", wake.strftime("%Y-%m-%d %H:%M:%S"))
            time.sleep(delay)
    except KeyboardInterrupt:
        log.info("Stopping")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
