"""Read-only diagnostic of the tickets in the database the dashboard reads.

For every ticket and each email on it, shows which rule made it a ticket (and the
phrase and field that matched), the sender, and, re-fetched from Gmail with
format=metadata, the email's labels and its List-Unsubscribe / Auto-Submitted
headers. Then dry-runs three filters and shows which tickets each would remove:

  F1  a weak word is the only match and the email has List-Unsubscribe
  F2  the email is in Gmail's Promotions or Social category
  F3  the reverted LinkedIn/Handshake per-sender rule (SENDER_RULE below)

A ticket counts as removed by a filter when every email on it is dropped.

Nothing is written: the database is opened read-only, and the Gmail token is
refreshed in memory only (token.json is not rewritten).

    python -m scripts.diagnose              # database from config.json (what the dashboard reads)
    python -m scripts.diagnose --db x.db
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from google.auth.transport.requests import Request
from googleapiclient.discovery import build

from tracker import db
from tracker.login import load_token
from tracker.process import (
    Category, ParsedEmail, _domain_is, _find_phrase, _headers, check,
)

# The per-sender rule as it was in sender_rules.json before it was reverted (it was
# never committed). Rows are checked top to bottom; first match wins.
SENDER_RULE = [
    ("linkedin.com", [
        (("your application",), Category.JOB_RELATED),
        (("sent you a message", "new message"), Category.UNSURE),
    ], Category.NOT_JOB_RELATED),
    ("joinhandshake.com", [
        (("application sent to",), Category.JOB_RELATED),
        (("followed up", "followed-up", "new message"), Category.UNSURE),
    ], Category.NOT_JOB_RELATED),
]

RULE_NAMES = {
    0: "sender rule", 1: "job alert", 2: "platform", 3: "strong phrase", 4: "weak word",
    5: "none", 6: "weak word, bulk mail",
}
FIELD_NAMES = {"body": "body", "HTML body": "HTML", "snippet": "snippet", "subject": "subject"}


@dataclass
class Row:
    ticket_id: int
    message_id: str
    sender: str
    domain: str
    subject: str
    rule: str
    phrase: str
    where: str
    labels: list[str]
    headers: dict[str, str]
    mime_type: str
    f1: str
    f2: bool
    f3: bool
    f3_why: str


def gmail_service():
    creds = load_token()
    if creds is None:
        sys.exit("No usable Gmail token; run `python -m tracker.login` first.")
    if not creds.valid:
        creds.refresh(Request())  # in memory only; token.json is left as it is
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def sender_rule(domain: str, subject: str) -> tuple[Category, str] | None:
    """Result of the reverted per-sender rule, or None if the sender has no rule."""
    for sender, rows, otherwise in SENDER_RULE:
        if not (domain and _domain_is(domain, sender)):
            continue
        for phrases, result in rows:
            hit = _find_phrase(phrases, [("subject", subject)])
            if hit:
                return result, f"{sender}: subject contains {hit[0]!r} -> {result.value}"
        return otherwise, f"{sender}: no subject row matched -> otherwise {otherwise.value}"
    return None


def diagnose(conn: sqlite3.Connection, service) -> list[Row]:
    rows = []
    emails = conn.execute(
        "SELECT e.*, t.id AS tid FROM emails e JOIN tickets t ON t.id = e.ticket_id "
        "ORDER BY t.id, e.date_utc"
    ).fetchall()
    for e in emails:
        meta = (
            service.users().messages()
            .get(userId="me", id=e["message_id"], format="metadata")
            .execute(num_retries=7)
        )
        payload = meta.get("payload", {})
        headers = _headers(payload)
        address = e["sender_address"]
        domain = address.rsplit("@", 1)[-1] if "@" in address else ""

        # Rebuild what check() saw. The stored text is the plain-text body (or the HTML
        # converted to text when there was no plain part). The separate HTML copy is not
        # stored, so a match that only existed there cannot be reproduced.
        email = ParsedEmail(
            message_id=e["message_id"], thread_id=e["thread_id"],
            sender_name=e["sender_name"] or "", sender_address=address,
            subject=e["subject"], received_at=datetime.fromisoformat(e["date_utc"]),
            labels=list(meta.get("labelIds", [])),
            message_id_header=headers.get("message-id"),
            auto_submitted=headers.get("auto-submitted"),
            body=e["text"], body_source="stored", headers=headers,
            html_body="", snippet=meta.get("snippet", ""),
        )
        result = check(email)
        if result.rule in (2, 3, 4):
            rule = RULE_NAMES[result.rule]
            m = re.search(r"'(.+?)' in (.+)$", result.reason)
            phrase, where = (m[1], FIELD_NAMES.get(m[2], m[2])) if m else (result.reason, "headers")
        else:
            # Not reproducible from subject/stored body/snippet: it matched in the HTML copy.
            rule, phrase, where = "strong/weak (HTML copy)", "?", "HTML (inferred)"

        has_unsub = "list-unsubscribe" in headers
        if rule == "weak word":
            f1 = "yes" if has_unsub else "no"
        elif rule.endswith("(HTML copy)"):
            f1 = "yes?" if has_unsub else "no"  # yes only if the HTML match was a weak word
        else:
            f1 = "no"
        labels = list(meta.get("labelIds", []))
        f2 = bool({"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL"} & set(labels))
        decided = sender_rule(domain, e["subject"])
        f3 = bool(decided and decided[0] is Category.NOT_JOB_RELATED)
        f3_why = decided[1] if decided else "no per-sender rule for this sender"

        rows.append(Row(
            ticket_id=e["tid"], message_id=e["message_id"], sender=address, domain=domain,
            subject=e["subject"], rule=rule, phrase=phrase, where=where, labels=labels,
            headers=headers, mime_type=payload.get("mimeType", ""),
            f1=f1, f2=f2, f3=f3, f3_why=f3_why,
        ))
    return rows


def _cell(text: str, width: int) -> str:
    text = " ".join(str(text).split()).replace("|", "/")
    return text if len(text) <= width else text[: width - 1] + "…"


def _yn(value) -> str:
    return value if isinstance(value, str) else ("yes" if value else "no")


def _short_labels(labels: list[str]) -> str:
    keep = [l.replace("CATEGORY_", "C:") for l in labels if not l.startswith("Label_")]
    return ",".join(sorted(keep))


def report(rows: list[Row]) -> None:
    print("| Ticket | Sender domain | Subject | Rule: phrase (where) | Labels | List-Unsub | Auto-Sub "
          "| F1 weak+unsub | F2 promo/social | F3 sender rule |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        print(
            f"| {r.ticket_id} | {r.domain} | {_cell(r.subject, 48)} "
            f"| {r.rule}: {_cell(r.phrase, 22)} ({r.where}) | {_short_labels(r.labels)} "
            f"| {_yn('list-unsubscribe' in r.headers)} | {r.headers.get('auto-submitted', 'no')} "
            f"| {r.f1} | {_yn(r.f2)} | {_yn(r.f3)} |"
        )

    print("\nF3, per email (which row of the per-sender rule decided it):")
    for r in rows:
        print(f"  ticket {r.ticket_id} {_cell(r.subject, 50)!r}: "
              f"{'DROP' if r.f3 else 'keep'} — {r.f3_why}")

    print("\nOther signals per email:")
    print("| Ticket | Sender | MIME | IMPORTANT | Precedence | List-Id | Feedback-ID |")
    print("|---|---|---|---|---|---|---|")
    for r in rows:
        h = r.headers
        print(f"| {r.ticket_id} | {r.sender} | {r.mime_type} | {_yn('IMPORTANT' in r.labels)} "
              f"| {h.get('precedence', '-')} | {_yn('list-id' in h)} | {_yn('feedback-id' in h)} |")

    tickets = sorted({r.ticket_id for r in rows})
    by_ticket = {t: [r for r in rows if r.ticket_id == t] for t in tickets}

    def removed(pred) -> set[int]:
        return {t for t, rs in by_ticket.items() if all(pred(r) for r in rs)}

    f1 = removed(lambda r: r.f1 == "yes")
    f1_maybe = removed(lambda r: r.f1 in ("yes", "yes?"))
    f2 = removed(lambda r: r.f2)
    f3 = removed(lambda r: r.f3)
    print(f"\nTickets: {len(tickets)} ({len(rows)} emails)")
    print(f"F1 weak word only + List-Unsubscribe: removes {len(f1)}"
          f" (up to {len(f1_maybe)} counting HTML-copy matches that may be weak words): {sorted(f1_maybe)}")
    print(f"F2 Promotions/Social category:       removes {len(f2)}: {sorted(f2)}")
    print(f"F3 reverted per-sender rule:         removes {len(f3)}: {sorted(f3)}")
    print(f"Any of F1/F2/F3:                      removes {len(f1_maybe | f2 | f3)}; "
          f"kept by all: {[t for t in tickets if t not in f1_maybe | f2 | f3]}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", help="database file (default: db_path from config.json)")
    args = parser.parse_args()
    path = Path(args.db) if args.db else db.get_db_path()
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)  # read-only
    conn.row_factory = sqlite3.Row
    try:
        print(f"Database: {path}\n")
        report(diagnose(conn, gmail_service()))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
