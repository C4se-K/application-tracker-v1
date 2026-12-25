"""tracker.process.parse_message on synthetic full-format Gmail messages."""

import base64
import unittest
from datetime import datetime, timezone
from unittest import mock

from tracker.process import Category, CheckResult, check, html_to_text, parse_message, process


def _b64(text: str, charset: str = "utf-8") -> str:
    return base64.urlsafe_b64encode(text.encode(charset)).decode().rstrip("=")


def _part(mime_type: str, text: str, headers=None, filename: str = "") -> dict:
    return {
        "mimeType": mime_type,
        "filename": filename,
        "headers": headers or [],
        "body": {"data": _b64(text), "size": len(text)},
    }


def _message(parts=None, body_part=None, headers=None, **extra) -> dict:
    payload = body_part or {"mimeType": "multipart/alternative", "headers": [], "parts": parts or []}
    payload = dict(payload)
    payload["headers"] = [
        {"name": "From", "value": "Jane Doe <Jane@Example.com>"},
        {"name": "Subject", "value": "Hello"},
        {"name": "Message-ID", "value": "<abc@example.com>"},
        *(headers or []),
        *payload.get("headers", []),
    ]
    return {
        "id": "msg1",
        "threadId": "thr1",
        "labelIds": ["INBOX", "UNREAD"],
        "internalDate": "1766400000000",
        "payload": payload,
        **extra,
    }


class ParseMessageTest(unittest.TestCase):
    def test_basic_fields(self):
        email = parse_message(_message(parts=[_part("text/plain", "Hi there")]))
        self.assertEqual(email.message_id, "msg1")
        self.assertEqual(email.thread_id, "thr1")
        self.assertEqual(email.sender_name, "Jane Doe")
        self.assertEqual(email.sender_address, "jane@example.com")
        self.assertEqual(email.subject, "Hello")
        self.assertEqual(email.labels, ["INBOX", "UNREAD"])
        self.assertEqual(email.message_id_header, "<abc@example.com>")
        self.assertIsNone(email.auto_submitted)
        self.assertEqual(email.received_at, datetime(2025, 12, 22, 10, 40, tzinfo=timezone.utc))
        self.assertEqual(email.body, "Hi there")
        self.assertEqual(email.body_source, "plain")

    def test_auto_submitted_header(self):
        email = parse_message(_message(
            parts=[_part("text/plain", "x")],
            headers=[{"name": "auto-submitted", "value": " auto-generated "}],
        ))
        self.assertEqual(email.auto_submitted, "auto-generated")

    def test_encoded_subject_and_sender_name(self):
        email = parse_message(_message(
            parts=[_part("text/plain", "x")],
            headers=[],
        ) | {"payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "=?UTF-8?B?SsO8cmdlbg==?= <j@example.com>"},
                {"name": "Subject", "value": "=?UTF-8?Q?Caf=C3=A9_offer?="},
            ],
            "body": {"data": _b64("x")},
        }})
        self.assertEqual(email.sender_name, "Jürgen")
        self.assertEqual(email.subject, "Café offer")

    def test_plain_preferred_over_html(self):
        email = parse_message(_message(parts=[
            _part("text/plain", "plain version"),
            _part("text/html", "<p>html version</p>"),
        ]))
        self.assertEqual((email.body, email.body_source), ("plain version", "plain"))

    def test_html_only_falls_back_to_html(self):
        email = parse_message(_message(parts=[
            _part("text/html", "<html><head><style>p{}</style></head><body><p>Hi &amp; bye</p></body></html>"),
        ]))
        self.assertEqual((email.body, email.body_source), ("Hi & bye", "html"))

    def test_empty_plain_falls_back_to_html(self):
        email = parse_message(_message(parts=[
            _part("text/plain", "  \r\n "),
            _part("text/html", "<div>From html</div>"),
        ]))
        self.assertEqual((email.body, email.body_source), ("From html", "html"))

    def test_html_inside_plain_part_is_cleaned(self):
        email = parse_message(_message(parts=[
            _part("text/plain", 'Write to <jane@x.com>.<br />Line 2 &amp; more <a href="u">link</a>'),
        ]))
        self.assertEqual(email.body_source, "plain")
        self.assertIn("<jane@x.com>", email.body)
        self.assertIn("Line 2 & more link", email.body)
        self.assertNotIn("<br", email.body)
        self.assertNotIn("&amp;", email.body)

    def test_attachments_ignored_and_nested_parts_found(self):
        email = parse_message(_message(body_part={
            "mimeType": "multipart/mixed",
            "headers": [],
            "parts": [
                {"mimeType": "multipart/alternative", "headers": [], "parts": [
                    _part("text/plain", "the body"),
                ]},
                _part("text/plain", "attached notes", filename="notes.txt"),
                _part("text/plain", "inline-attached", headers=[
                    {"name": "Content-Disposition", "value": "attachment"},
                ]),
            ],
        }))
        self.assertEqual(email.body, "the body")

    def test_charset_from_content_type(self):
        part = {
            "mimeType": "text/plain",
            "headers": [{"name": "Content-Type", "value": 'text/plain; charset="iso-8859-1"'}],
            "body": {"data": _b64("café", "iso-8859-1")},
        }
        self.assertEqual(parse_message(_message(parts=[part])).body, "café")

    def test_no_text_at_all(self):
        email = parse_message(_message(parts=[_part("image/png", "binary", filename="a.png")]))
        self.assertEqual((email.body, email.body_source), ("", "none"))


class HtmlToTextTest(unittest.TestCase):
    def test_conversion(self):
        text = html_to_text(
            "Reply to <jane@x.com> soon.<br>Line 2 &amp; more<br />\n"
            '<a href="u">link</a> <table><tr><td>A</td><td>B</td></tr></table>'
            "<style>p{}</style>done"
        )
        self.assertEqual(text, "Reply to <jane@x.com> soon.\nLine 2 & more\n\nlink\n\nA B\n\ndone")


class ProcessRoutingTest(unittest.TestCase):
    def setUp(self):
        self.message = _message(parts=[_part("text/plain", "Thanks for applying")])

    def test_check_returns_result_and_reason(self):
        result = check(parse_message(self.message))
        self.assertIs(result.category, Category.JOB_RELATED)
        self.assertEqual(result.category, "job_related")
        self.assertEqual(result.rule, 3)
        self.assertEqual(result.reason, "application phrase 'thanks for applying' in body")

    def test_job_related_calls_update_ticket_and_logs_reason(self):
        with mock.patch("tracker.process.update_ticket") as update_ticket, \
             self.assertLogs("application-tracker", level="INFO") as logs:
            process(self.message)
        update_ticket.assert_called_once()
        [email] = update_ticket.call_args.args
        self.assertEqual(email.message_id, "msg1")
        self.assertEqual(logs.output, [
            "INFO:application-tracker:Message msg1: job_related "
            "(rule 3: application phrase 'thanks for applying' in body)"
        ])

    def test_unsure_is_routed_like_job_related(self):
        result = CheckResult(Category.UNSURE, 4, "job word 'role' in body")
        with mock.patch("tracker.process.check", return_value=result), \
             mock.patch("tracker.process.update_ticket") as update_ticket, \
             self.assertLogs("application-tracker", level="INFO") as logs:
            process(self.message)
        update_ticket.assert_called_once()
        self.assertEqual(logs.output, [
            "INFO:application-tracker:Message msg1: unsure (rule 4: job word 'role' in body)"
        ])

    def test_not_job_related_does_not_call_update_ticket(self):
        result = CheckResult(Category.NOT_JOB_RELATED, 5, "no rule matched")
        with mock.patch("tracker.process.check", return_value=result), \
             mock.patch("tracker.process.update_ticket") as update_ticket, \
             self.assertLogs("application-tracker", level="INFO") as logs:
            process(self.message)
        update_ticket.assert_not_called()
        self.assertEqual(logs.output, [
            "INFO:application-tracker:Message msg1: not_job_related (rule 5: no rule matched)"
        ])


if __name__ == "__main__":
    unittest.main()
