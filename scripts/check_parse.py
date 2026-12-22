"""Check process.parse_message() against the newest emails in the Gmail account.

Fetches the newest N messages (default 100; spam/trash included, drafts excluded),
parses each one and reports how many came back with an empty body, leftover HTML,
or an error, listing the failing message ids. Nothing is written to the database.

    python -m scripts.check_parse              # summary only
    python -m scripts.check_parse --show       # also print every parsed email
    python -m scripts.check_parse --count 10   # fewer messages
"""

from __future__ import annotations

import argparse
import re
import sys

from googleapiclient.discovery import build

from tracker import sync
from tracker.login import get_credentials
from tracker.process import ParsedEmail, parse_message

LEFTOVER_HTML = re.compile(
    r"</?(html|head|body|div|p|br|span|table|tbody|tr|td|th|a|img|style|script|font|center)\b[^>]*>"
    r"|&(nbsp|amp|lt|gt|quot|#\d+|#x[0-9a-f]+);",
    re.IGNORECASE,
)


def show(email: ParsedEmail) -> None:
    print("=" * 78)
    print(f"Message id:     {email.message_id}")
    print(f"Thread id:      {email.thread_id}")
    print(f"From:           {email.sender_name!r} <{email.sender_address}>")
    print(f"Subject:        {email.subject}")
    print(f"Received (UTC): {email.received_at:%Y-%m-%d %H:%M:%S}")
    print(f"Labels:         {', '.join(email.labels)}")
    print(f"Message-ID:     {email.message_id_header}")
    print(f"Auto-Submitted: {email.auto_submitted}")
    print(f"Body ({email.body_source}, {len(email.body)} chars):")
    print("-" * 78)
    print(email.body)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--count", type=int, default=100, help="messages to fetch (default 100)")
    parser.add_argument("--show", action="store_true", help="print each parsed email")
    args = parser.parse_args()

    service = build("gmail", "v1", credentials=get_credentials(), cache_discovery=False)
    messages = sync._fetch_full(service, sync._newest_ids(service, args.count))

    empty: list[str] = []
    leftover: list[str] = []
    errors: list[tuple[str, str]] = []
    sources = {"plain": 0, "html": 0, "none": 0}

    for message in messages:
        message_id = message.get("id", "<unknown>")
        try:
            email = parse_message(message)
        except Exception as exc:
            errors.append((message_id, f"{type(exc).__name__}: {exc}"))
            continue
        sources[email.body_source] += 1
        if not email.body.strip():
            empty.append(message_id)
        elif LEFTOVER_HTML.search(email.body):
            leftover.append(message_id)
        if args.show:
            show(email)

    if args.show:
        print("=" * 78)
    ok = len(messages) - len(empty) - len(leftover) - len(errors)
    print(f"\nChecked {len(messages)} message(s)")
    print(f"  ok:            {ok}")
    print(f"  empty body:    {len(empty)}")
    print(f"  leftover html: {len(leftover)}")
    print(f"  errors:        {len(errors)}")
    print(f"  body source:   plain={sources['plain']} html={sources['html']} none={sources['none']}")
    for label, ids in (("Empty body", empty), ("Leftover html", leftover)):
        if ids:
            print(f"\n{label}:")
            for message_id in ids:
                print(f"  {message_id}")
    if errors:
        print("\nErrors:")
        for message_id, error in errors:
            print(f"  {message_id}  {error}")

    sys.exit(1 if empty or leftover or errors else 0)


if __name__ == "__main__":
    main()
