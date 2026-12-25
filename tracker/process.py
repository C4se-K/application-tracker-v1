"""Handle one scraped email.

main.py calls ``process(message)`` once per message, oldest first. ``message`` is a
full-format Gmail message resource (see sync.py). Any exception raised here is
logged by main.py in the ``process_errors`` table; the rest of the batch continues.

Pipeline:
1. ``parse_message()`` flattens Gmail's nested payload/parts structure into a
   ``ParsedEmail`` with plain-text values.
2. ``check()`` classifies it as job_related, not_job_related or unsure (placeholder).
3. job_related emails go to ``update_ticket()`` (placeholder); the other two
   outcomes do nothing yet. The message id and branch are logged.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr
from enum import Enum
from html.parser import HTMLParser

log = logging.getLogger("application-tracker")  # same logger as main.py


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


def _extract_body(payload: dict) -> tuple[str, str]:
    plain: list[str] = []
    html: list[str] = []
    _collect_text_parts(payload, plain, html)
    plain_text = _clean_whitespace("\n\n".join(plain))
    if plain_text and _LOOKS_LIKE_HTML.search(plain_text):
        plain_text = html_to_text(plain_text)
    if plain_text:
        return plain_text, "plain"
    html_text = html_to_text("\n".join(html)) if html else ""
    if html_text:
        return html_text, "html"
    return "", "none"


# --- public ------------------------------------------------------------------

def parse_message(message: dict) -> ParsedEmail:
    """Flatten a full-format Gmail message into a ``ParsedEmail``."""
    payload = message["payload"]
    headers = _headers(payload)

    raw_name, address = parseaddr(headers.get("from", ""))
    body, body_source = _extract_body(payload)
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
    )


class Category(str, Enum):
    """Outcome of ``check()``; compares equal to the plain strings."""

    JOB_RELATED = "job_related"
    NOT_JOB_RELATED = "not_job_related"
    UNSURE = "unsure"


def check(email: ParsedEmail) -> Category:
    """Classify an email. Placeholder: always job_related."""
    # TODO: real classification.
    return Category.JOB_RELATED


def update_ticket(email: ParsedEmail) -> None:
    """Create or update the application ticket for a job-related email. Placeholder."""
    # TODO: implement.


def process(message: dict) -> None:
    """Parse a Gmail message, classify it, and route it."""
    email = parse_message(message)
    category = check(email)
    log.info("Message %s: %s", email.message_id, category.value)
    if category is Category.JOB_RELATED:
        update_ticket(email)
    elif category is Category.NOT_JOB_RELATED:
        ...  # TODO
    else:  # Category.UNSURE
        ...  # TODO
