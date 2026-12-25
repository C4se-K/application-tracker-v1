"""Handle one scraped email.

main.py calls ``process(message)`` once per message, oldest first. ``message`` is a
full-format Gmail message resource (see sync.py). Any exception raised here is
logged by main.py in the ``process_errors`` table; the rest of the batch continues.

Pipeline:
1. ``parse_message()`` flattens Gmail's nested payload/parts structure into a
   ``ParsedEmail`` with plain-text values.
2. ``check()`` classifies it as job_related, not_job_related or unsure using
   sender_rules.json and the phrase/domain lists in rules.json (repo root).
   The first matching rule wins:

   0. sender has its own rules        -> its subject rules decide, or it falls
      (sender_rules.json)                through to rules 1-5 ("normal_rules")
   1. job alert / newsletter phrase  -> not_job_related
      (subject, sender name, Reply-To name and List-Id only; never the body)
   2. sender is a hiring platform     -> job_related
   3. strong application phrase       -> job_related
   4. weak job word                   -> unsure
   6.   ... but the mail has a List-Unsubscribe header -> not_job_related
        (bulk-mail filter; on unless the sender's rules set "bulk_filter": false)
   5. nothing matched                 -> not_job_related

3. job_related and unsure emails go to ``update_ticket()``, which stores them on a
   ticket (one per Gmail thread);
   not_job_related emails are skipped. The message id, outcome and reason are logged.
"""

from __future__ import annotations

import base64
import functools
import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parseaddr
from enum import Enum
from html.parser import HTMLParser
from pathlib import Path

from . import db
from .db import PROJECT_ROOT

log = logging.getLogger("application-tracker")  # same logger as main.py

RULES_PATH = PROJECT_ROOT / "rules.json"
SENDER_RULES_PATH = PROJECT_ROOT / "sender_rules.json"


@dataclass
class ParsedEmail:
    """Readable view of one Gmail message."""

    message_id: str  # Gmail message id
    thread_id: str
    sender_name: str  # "" if the From header has no display name
    sender_address: str  # lower-cased
    subject: str
    received_at: datetime  # Gmail's internalDate, as an aware UTC datetime
    labels: list[str]
    message_id_header: str | None  # RFC 5322 Message-ID header
    auto_submitted: str | None  # Auto-Submitted header (e.g. "auto-generated")
    body: str  # plain text ("" if the email has no text at all)
    body_source: str  # "plain", "html" or "none": where ``body`` came from
    # Extra material for check(); defaults keep hand-built instances working.
    headers: dict[str, str] = field(default_factory=dict)  # every header, lower-cased names
    html_body: str = ""  # the HTML part(s) as text, even when ``body`` came from text/plain
    snippet: str = ""  # Gmail's snippet


# --- headers -----------------------------------------------------------------

def _decode_header_value(value: str) -> str:
    """Decode RFC 2047 encoded words (=?UTF-8?B?...?=); fall back to the raw value."""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _headers(payload: dict) -> dict[str, str]:
    """Header names lower-cased; the first occurrence of each wins."""
    headers: dict[str, str] = {}
    for header in payload.get("headers", []):
        headers.setdefault(header["name"].lower(), header.get("value", ""))
    return headers


# --- body --------------------------------------------------------------------

def _content_type(part: dict) -> tuple[str, str]:
    """(mime type, charset) of a part, using its Content-Type header when present."""
    msg = Message()
    content_type = _headers(part).get("content-type")
    if content_type:
        msg["Content-Type"] = content_type
    mime_type = (part.get("mimeType") or msg.get_content_type() or "").lower()
    charset = msg.get_content_charset() or "utf-8"
    return mime_type, charset


def _is_attachment(part: dict) -> bool:
    if part.get("filename"):
        return True
    disposition = _headers(part).get("content-disposition", "")
    return disposition.strip().lower().startswith("attachment")


def _decode_body(part: dict, charset: str) -> str:
    data = part.get("body", {}).get("data")
    if not data:
        return ""
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:  # unknown charset name
        return raw.decode("utf-8", errors="replace")


def _collect_text_parts(part: dict, plain: list[str], html: list[str]) -> None:
    """Walk the MIME tree, appending decoded text/plain and text/html bodies."""
    mime_type, charset = _content_type(part)
    if mime_type.startswith("multipart/") or part.get("parts"):
        for child in part.get("parts", []):
            _collect_text_parts(child, plain, html)
        return
    if _is_attachment(part):
        return
    if mime_type == "text/plain":
        plain.append(_decode_body(part, charset))
    elif mime_type == "text/html":
        html.append(_decode_body(part, charset))


# Real HTML markup (not "<someone@example.com>"): some senders put HTML in text/plain.
_LOOKS_LIKE_HTML = re.compile(
    r"</?(html|head|body|div|p|br|span|table|tbody|thead|tr|td|th|a|img|b|i|u|strong|em"
    r"|font|center|ul|ol|li|h[1-6]|style|script|meta|hr)\b[^>]*>"
    r"|&(nbsp|amp|lt|gt|quot|apos|#\d+|#x[0-9a-f]+);",
    re.IGNORECASE,
)

# Tags dropped by the converter; anything else in angle brackets is kept as written.
_KNOWN_TAGS = {
    "html", "head", "body", "title", "meta", "link", "style", "script", "base",
    "div", "p", "br", "span", "table", "thead", "tbody", "tfoot", "tr", "td", "th",
    "a", "img", "b", "i", "u", "s", "strong", "em", "small", "big", "sup", "sub",
    "font", "center", "ul", "ol", "li", "dl", "dt", "dd", "h1", "h2", "h3", "h4",
    "h5", "h6", "hr", "blockquote", "pre", "code", "section", "article", "header",
    "footer", "nav", "main", "figure", "figcaption", "caption", "col", "colgroup",
    "o:p", "v:shape", "v:rect", "v:roundrect", "v:fill", "v:textbox", "picture",
    "source", "abbr", "address", "label", "button", "input", "form", "wbr", "svg",
    "path", "noscript", "xml",
}


class _HTMLToText(HTMLParser):
    _SKIP = {"script", "style", "head", "title"}
    _BLOCK = {
        "p", "div", "br", "li", "tr", "table", "hr", "ul", "ol", "blockquote",
        "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "header", "footer",
    }
    _CELL = {"td", "th"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def _keep_raw(self, tag: str) -> bool:
        """Unknown "tags" (e.g. <someone@example.com>) are text, not markup."""
        if tag in _KNOWN_TAGS:
            return False
        if not self._skip_depth:
            self._chunks.append(self.get_starttag_text() or "")
        return True

    def handle_starttag(self, tag, attrs):
        if self._keep_raw(tag):
            return
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self._chunks.append("\n")
        elif tag in self._CELL:
            self._chunks.append(" ")

    def handle_startendtag(self, tag, attrs):
        if self._keep_raw(tag):
            return
        if tag in self._BLOCK:
            self._chunks.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK:
            self._chunks.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self._chunks.append(data)

    def text(self) -> str:
        return "".join(self._chunks)


def _clean_whitespace(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Invisible spacer characters common in marketing emails.
    text = re.sub("[\u200b\u200c\u200d\u2060\ufeff\u034f\u00ad]", "", text)
    text = text.replace("\u00a0", " ")
    lines = [re.sub(r"[ \t\f\v]+", " ", line).strip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def html_to_text(html: str) -> str:
    """Convert an HTML email body to readable plain text."""
    parser = _HTMLToText()
    parser.feed(html)
    parser.close()
    return _clean_whitespace(parser.text())


def _extract_body(payload: dict) -> tuple[str, str, str]:
    """(body, body source, text of the HTML parts)."""
    plain: list[str] = []
    html: list[str] = []
    _collect_text_parts(payload, plain, html)
    html_text = html_to_text("\n".join(html)) if html else ""
    plain_text = _clean_whitespace("\n\n".join(plain))
    if plain_text and _LOOKS_LIKE_HTML.search(plain_text):
        plain_text = html_to_text(plain_text)
    if plain_text:
        return plain_text, "plain", html_text
    if html_text:
        return html_text, "html", html_text
    return "", "none", ""


# --- public ------------------------------------------------------------------

def parse_message(message: dict) -> ParsedEmail:
    """Flatten a full-format Gmail message into a ``ParsedEmail``."""
    payload = message["payload"]
    headers = _headers(payload)

    raw_name, address = parseaddr(headers.get("from", ""))
    body, body_source, html_body = _extract_body(payload)
    message_id_header = headers.get("message-id")
    auto_submitted = headers.get("auto-submitted")

    return ParsedEmail(
        message_id=message["id"],
        thread_id=message.get("threadId", ""),
        sender_name=_decode_header_value(raw_name).strip(),
        sender_address=address.strip().lower(),
        subject=_decode_header_value(headers.get("subject", "")).strip(),
        received_at=datetime.fromtimestamp(int(message["internalDate"]) / 1000, tz=timezone.utc),
        labels=list(message.get("labelIds", [])),
        message_id_header=message_id_header.strip() if message_id_header else None,
        auto_submitted=auto_submitted.strip() if auto_submitted else None,
        body=body,
        body_source=body_source,
        headers=headers,
        html_body=html_body,
        snippet=message.get("snippet", ""),
    )


class Category(str, Enum):
    """Outcome of ``check()``; compares equal to the plain strings."""

    JOB_RELATED = "job_related"
    NOT_JOB_RELATED = "not_job_related"
    UNSURE = "unsure"


@dataclass(frozen=True)
class CheckResult:
    """What ``check()`` decided, which rule (0-6) decided it, and why."""

    category: Category
    rule: int
    reason: str


# --- rules -------------------------------------------------------------------

RULE_KEYS = ("alert_phrases", "platforms", "strong_phrases", "weak_words")


@functools.lru_cache(maxsize=None)
def load_rules(path: Path = RULES_PATH) -> dict[str, tuple[str, ...]]:
    """The phrase and domain lists from rules.json, lower-cased. Cached per path."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return {
        key: tuple(_normalise(str(item)) for item in data.get(key, []) if str(item).strip())
        for key in RULE_KEYS
    }


NORMAL_RULES = "normal_rules"  # sender_rules.json "otherwise": fall through to rules 1-5


@dataclass(frozen=True)
class SubjectRule:
    """One sender subject rule; matches when every condition given holds."""

    starts_with: str | None  # whole word(s) at the start of the subject
    contains: tuple[str, ...]  # any of these phrases (whole words); empty = no condition
    result: Category


@dataclass(frozen=True)
class SenderRule:
    """One entry of sender_rules.json."""

    sender_ends_with: str  # domain; matches it and its subdomains
    subject_rules: tuple[SubjectRule, ...]
    otherwise: Category | str  # a Category, or NORMAL_RULES
    bulk_filter: bool  # whether rule 6 (weak word + List-Unsubscribe) applies


@functools.lru_cache(maxsize=None)
def load_sender_rules(path: Path = SENDER_RULES_PATH) -> tuple[SenderRule, ...]:
    """The per-sender rules from sender_rules.json, in file order. Cached per path.

    Raises ValueError for an unknown result or "otherwise" value (e.g. a typo).
    """
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    senders = []
    for entry in data.get("senders", []):
        subject_rules = []
        for rule in entry.get("subject_rules", []):
            starts = _normalise(rule.get("starts_with", "")) or None
            contains = tuple(_normalise(p) for p in rule.get("contains", []) if p.strip())
            if not starts and not contains:
                raise ValueError(f"subject rule without conditions: {rule}")
            subject_rules.append(SubjectRule(starts, contains, Category(rule["result"])))
        otherwise = entry.get("otherwise", NORMAL_RULES)
        senders.append(SenderRule(
            sender_ends_with=_normalise(entry["sender_ends_with"]).lstrip("@."),
            subject_rules=tuple(subject_rules),
            otherwise=otherwise if otherwise == NORMAL_RULES else Category(otherwise),
            bulk_filter=bool(entry.get("bulk_filter", True)),
        ))
    return tuple(senders)


_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})


def _normalise(text: str) -> str:
    """Lower-case, straight quotes, every run of whitespace (line breaks too) -> one space."""
    return re.sub(r"\s+", " ", text.translate(_QUOTES).lower()).strip()


@functools.lru_cache(maxsize=None)
def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    """Whole-word match, plural allowed: "role" matches "roles" but not "control"."""
    words = phrase.split()
    return re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, words)) + r"(?:s|es)?(?!\w)")


def _find_phrase(phrases: tuple[str, ...], fields: list[tuple[str, str]]) -> tuple[str, str] | None:
    """First (phrase, field name) where a phrase appears in a field, else None."""
    for name, text in fields:
        text = _normalise(text)
        if not text:
            continue
        for phrase in phrases:
            if _phrase_pattern(phrase).search(text):
                return phrase, name
    return None


def _decoded_addresses(value: str) -> list[tuple[str, str]]:
    """(display name, lower-cased address) pairs from an address header."""
    return [
        (_decode_header_value(name).strip(), addr.strip().lower())
        for name, addr in getaddresses([value])
        if name or addr
    ]


def _content_fields(email: ParsedEmail) -> list[tuple[str, str]]:
    """The text a person reads: subject, body, HTML version, Gmail snippet."""
    fields = [("subject", email.subject), ("body", email.body)]
    if email.html_body and email.html_body != email.body:
        fields.append(("HTML body", email.html_body))
    fields.append(("snippet", email.snippet))
    return fields


def _alert_fields(email: ParsedEmail) -> list[tuple[str, str]]:
    """Where alert mail announces itself: subject and sender-side headers, never the body.

    Real application mail often has a "sign up for job alerts" footer, so the body,
    HTML body and snippet are not searched for alert phrases.
    """
    reply_to_names = " ".join(
        name for name, _ in _decoded_addresses(email.headers.get("reply-to", ""))
    )
    return [
        ("subject", email.subject),
        ("sender name", email.sender_name),
        ("Reply-To name", reply_to_names),
        ("List-Id", _decode_header_value(email.headers.get("list-id", ""))),
    ]


_HOST = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+"
_HOST_AFTER_AT = re.compile(r"@(" + _HOST + r")")
_HOST_IN_URL = re.compile(r"[a-z][a-z0-9+.-]*://(?:[^/@\s>]*@)?(" + _HOST + r")")
_HOST_IN_ANGLES = re.compile(r"<(" + _HOST + r")>")


def _sender_domains(email: ParsedEmail) -> list[tuple[str, str]]:
    """(domain, header) pairs for every header that says who sent the mail."""
    domains: list[tuple[str, str]] = []
    if "@" in email.sender_address:
        domains.append((email.sender_address.rsplit("@", 1)[1], "From"))
    for header, label in (("reply-to", "Reply-To"), ("sender", "Sender"), ("return-path", "Return-Path")):
        for _, addr in _decoded_addresses(email.headers.get(header, "")):
            if "@" in addr:
                domains.append((addr.rsplit("@", 1)[1], label))
    message_id = (email.message_id_header or "").lower()
    domains += [(host, "Message-ID") for host in _HOST_AFTER_AT.findall(message_id)]
    list_id = email.headers.get("list-id", "").lower()
    domains += [(host, "List-Id") for host in _HOST_IN_ANGLES.findall(list_id)]
    unsubscribe = email.headers.get("list-unsubscribe", "").lower()
    domains += [(host, "List-Unsubscribe") for host in _HOST_AFTER_AT.findall(unsubscribe)]
    domains += [(host, "List-Unsubscribe") for host in _HOST_IN_URL.findall(unsubscribe)]
    return [(domain.strip(".>"), label) for domain, label in domains]


def _domain_is(domain: str, platform: str) -> bool:
    """Exact domain or a subdomain of it (boards.greenhouse.io yes, notgreenhouse.io no)."""
    return domain == platform or domain.endswith("." + platform)


# --- classification ----------------------------------------------------------

def _subject_rule_hit(rule: SubjectRule, subject: str) -> str | None:
    """Description of why ``rule`` matches the subject, or None."""
    text = _normalise(subject)
    parts = []
    if rule.starts_with:
        # Exact word(s) at the start: "new" matches "New Software..." but not "News"/"Newsletter".
        words = r"\s+".join(map(re.escape, rule.starts_with.split()))
        if not re.match(words + r"(?!\w)", text):
            return None
        parts.append(f"starts with {rule.starts_with!r}")
    if rule.contains:
        hit = _find_phrase(rule.contains, [("subject", text)])
        if not hit:
            return None
        parts.append(f"contains {hit[0]!r}")
    return " and ".join(parts)


def _sender_rule(email: ParsedEmail, sender_rules: tuple[SenderRule, ...]) -> SenderRule | None:
    """The first sender rule whose domain matches the From address, if any."""
    address = email.sender_address
    domain = address.rsplit("@", 1)[1] if "@" in address else ""
    for sender in sender_rules:
        if domain and _domain_is(domain, sender.sender_ends_with):
            return sender
    return None


def check(
    email: ParsedEmail,
    rules: dict[str, tuple[str, ...]] | None = None,
    sender_rules: tuple[SenderRule, ...] | None = None,
) -> CheckResult:
    """Classify an email with sender_rules.json and rules.json. The first matching rule wins."""
    if rules is None:
        rules = load_rules()
    if sender_rules is None:
        sender_rules = load_sender_rules()

    # 0. Sender has its own rules -> a matching subject rule, or "otherwise", decides
    sender = _sender_rule(email, sender_rules)
    if sender:
        for rule in sender.subject_rules:
            why = _subject_rule_hit(rule, email.subject)
            if why:
                return CheckResult(
                    rule.result, 0, f"sender rule {sender.sender_ends_with}: subject {why}"
                )
        if sender.otherwise != NORMAL_RULES:
            return CheckResult(
                sender.otherwise, 0,
                f"sender rule {sender.sender_ends_with}: no subject rule matched",
            )
    bulk_filter = sender.bulk_filter if sender else True

    # 1. Job alert or newsletter phrase -> not_job_related
    hit = _find_phrase(rules["alert_phrases"], _alert_fields(email))
    if hit:
        phrase, where = hit
        return CheckResult(Category.NOT_JOB_RELATED, 1, f"job alert phrase {phrase!r} in {where}")

    # 2. Sender is a hiring platform -> job_related
    for domain, where in _sender_domains(email):
        for platform in rules["platforms"]:
            if _domain_is(domain, platform):
                return CheckResult(
                    Category.JOB_RELATED, 2,
                    f"sender domain {domain!r} ({where}) is hiring platform {platform!r}",
                )

    # 3. Strong application phrase -> job_related
    hit = _find_phrase(rules["strong_phrases"], _content_fields(email))
    if hit:
        phrase, where = hit
        return CheckResult(Category.JOB_RELATED, 3, f"application phrase {phrase!r} in {where}")

    # 4. Weak job word -> unsure
    hit = _find_phrase(rules["weak_words"], _content_fields(email))
    if hit:
        word, where = hit
        # 6. ... unless it is bulk mail (List-Unsubscribe) -> not_job_related
        if bulk_filter and "list-unsubscribe" in email.headers:
            return CheckResult(
                Category.NOT_JOB_RELATED, 6,
                f"job word {word!r} in {where}, but bulk mail (List-Unsubscribe)",
            )
        return CheckResult(Category.UNSURE, 4, f"job word {word!r} in {where}")

    # 5. Nothing matched -> not_job_related
    return CheckResult(Category.NOT_JOB_RELATED, 5, "no rule matched")


# Phrases (searched like rule 3) that set a ticket's state; anything else is "waiting".
_REJECTED_PHRASES = ("move forward with other candidates", "not moving forward")
_ACTION_PHRASES = ("schedule an interview", "online assessment", "coding assessment")


def ticket_state(email: ParsedEmail) -> db.TicketState:
    """rejected / action_needed from the matching rules.json phrases, else waiting."""
    fields = _content_fields(email)
    if _find_phrase(_REJECTED_PHRASES, fields):
        return db.TicketState.REJECTED
    if _find_phrase(_ACTION_PHRASES, fields):
        return db.TicketState.ACTION_NEEDED
    return db.TicketState.WAITING


def update_ticket(email: ParsedEmail, conn: sqlite3.Connection | None = None) -> int | None:
    """Store a job-related email on its ticket and log the ticket's new state.

    Emails in the same Gmail thread share a ticket; otherwise a new ticket is made
    (company = sender name, or address if none; title = subject). An email already stored is skipped, so
    re-scraping the same mail is harmless. Returns the ticket id, or None if skipped.
    ``conn`` defaults to the database from config.json.
    """
    if conn is None:
        own_conn = db.connect()
        try:
            return update_ticket(email, own_conn)
        finally:
            own_conn.close()

    if conn.execute("SELECT 1 FROM emails WHERE message_id = ?", (email.message_id,)).fetchone():
        log.info("Message %s already stored; skipped", email.message_id)
        return None
    row = conn.execute(
        "SELECT ticket_id FROM emails WHERE thread_id = ? AND ticket_id IS NOT NULL "
        "ORDER BY date_utc LIMIT 1",
        (email.thread_id,),
    ).fetchone()
    if row:
        ticket_id = row[0]
    else:  # company/title not parsed yet: use the sender and subject of the first email
        ticket_id = db.create_ticket(
            conn,
            company=email.sender_name or email.sender_address,
            title=email.subject,
            created_at=email.received_at,
        )
    db.add_email(conn, email, ticket_id=ticket_id)
    db.add_update(
        conn, ticket_id=ticket_id, state=ticket_state(email),
        date=email.received_at, cause="email", message_id=email.message_id,
    )
    return ticket_id


def process(message: dict, conn: sqlite3.Connection | None = None) -> None:
    """Parse a Gmail message, classify it, and route it (tickets go to ``conn``)."""
    email = parse_message(message)
    result = check(email)
    log.info(
        "Message %s from %s %r: %s (rule %d: %s)",
        email.message_id, email.sender_address, email.subject,
        result.category.value, result.rule, result.reason,
    )
    # For now unsure is handled like job_related.
    if result.category in (Category.JOB_RELATED, Category.UNSURE):
        update_ticket(email, conn=conn)
