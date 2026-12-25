"""Export the newest Gmail messages to a CSV for hand-labelling a test set.

Fetches the newest N messages (default 500; spam/trash included, drafts
excluded) through tracker.sync's rate-limited helpers, parses each with
tracker.process.parse_message and writes one row per message, newest first:

    message_id, thread_id, date_utc, sender_name, sender_address, subject,
    labels, body, is_job

``is_job`` is "False" on every row: flip it to "True" by hand for job-related
mail. Read-only: nothing is written to the database. The file holds real mail,
so it is written outside the repo (next to the database) by default.

    python -m scripts.export_emails                  # newest 500 -> app-data folder
    python -m scripts.export_emails --count 50 --out sample.csv
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from pathlib import Path

from tracker import db, sync
from tracker.process import parse_message

COLUMNS = [
    "message_id", "thread_id", "date_utc", "sender_name", "sender_address",
    "subject", "labels", "body", "is_job",
]
DEFAULT_NAME = "emails_newest_{count}.csv"


def _date_utc(message: dict) -> str:
    try:
        return datetime.fromtimestamp(int(message["internalDate"]) / 1000, tz=timezone.utc).isoformat()
    except (KeyError, TypeError, ValueError):
        return ""


def to_row(message: dict) -> tuple[list[str], bool]:
    """One CSV row for a full-format Gmail message, and whether parsing succeeded.

    A message that fails to parse still gets a row (ids, date, labels and
    Gmail's snippet as the body) so the export keeps every message.
    """
    labels = ";".join(message.get("labelIds", []))
    try:
        email = parse_message(message)
    except Exception:
        return [
            message.get("id", ""), message.get("threadId", ""), _date_utc(message),
            "", "", "", labels, message.get("snippet", ""), "False",
        ], False
    return [
        email.message_id,
        email.thread_id,
        email.received_at.isoformat(),
        email.sender_name,
        email.sender_address,
        email.subject,
        labels,
        email.body,
        "False",
    ], True


def write_csv(rows: list[list[str]], path: Path) -> None:
    """Write the header and rows; utf-8 with BOM so Excel reads non-ASCII text."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
        writer.writerow(COLUMNS)
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, default=500, help="messages to fetch (default 500)")
    parser.add_argument("--out", type=Path, help="output CSV (default: next to the database)")
    args = parser.parse_args()
    if args.count <= 0:
        parser.error("--count must be positive")
    out = args.out or db.get_db_path().parent / DEFAULT_NAME.format(count=args.count)

    # Imported here so the module (and its tests) load without Google libraries configured.
    from googleapiclient.discovery import build
    from tracker.login import get_credentials

    service = build("gmail", "v1", credentials=get_credentials(), cache_discovery=False)
    print(f"Listing the newest {args.count} message(s)...")
    ids = sync._newest_ids(service, args.count)
    print(f"Fetching {len(ids)} message(s) (rate-limited, retries with backoff)...")
    messages = sync._fetch_full(service, ids)
    messages.reverse()  # _fetch_full returns oldest first; the CSV is newest first

    rows, failed = [], []
    for message in messages:
        row, ok = to_row(message)
        rows.append(row)
        if not ok:
            failed.append(row[0])

    write_csv(rows, out)
    print(f"Wrote {len(rows)} row(s) to {out}")
    if failed:
        print(f"{len(failed)} message(s) could not be parsed (snippet used as body): {', '.join(failed)}")


if __name__ == "__main__":
    main()
