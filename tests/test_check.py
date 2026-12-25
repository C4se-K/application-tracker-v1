"""tracker.process.check() on 100 made-up emails (none are real messages).

Each case is a full-format Gmail message, so it goes through parse_message() first.
``rule`` is what the rules in rules.json should decide; ``truly_job`` is what a person
reading the mail would say. The tests assert the rule outcome; where the two disagree
it is a known limitation of keyword rules, listed by running this file directly:

    python -m tests.test_check
"""

import base64
import sys
import unittest
from collections import Counter

import json
import tempfile
from pathlib import Path

from tracker.process import Category, check, load_rules, load_sender_rules, parse_message

J, N, U = Category.JOB_RELATED, Category.NOT_JOB_RELATED, Category.UNSURE
RULE_CATEGORY = {1: N, 2: J, 3: J, 4: U, 5: N, 6: N}  # rule 0 (sender rules) varies: category=


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode().rstrip("=")


def _part(mime_type: str, text: str) -> dict:
    return {"mimeType": mime_type, "filename": "", "headers": [], "body": {"data": _b64(text)}}


def mail(frm, subject, plain=None, html=None, headers=None, snippet=""):
    """A full-format Gmail message dict."""
    parts = []
    if plain is not None:
        parts.append(_part("text/plain", plain))
    if html is not None:
        parts.append(_part("text/html", html))
    payload = parts[0] if len(parts) == 1 else {"mimeType": "multipart/alternative", "parts": parts}
    payload = dict(payload)
    payload["headers"] = [
        {"name": "From", "value": frm},
        {"name": "Subject", "value": subject},
        *({"name": k, "value": v} for k, v in (headers or {}).items()),
    ]
    return {
        "id": "m", "threadId": "t", "labelIds": ["INBOX"],
        "internalDate": "1766400000000", "snippet": snippet, "payload": payload,
    }


def case(name, rule, truly_job, category=None, **message):
    return {
        "name": name, "rule": rule, "truly_job": truly_job,
        "category": category or RULE_CATEGORY[rule], "message": mail(**message),
    }


CASES = [
    # --- 1. job alert / newsletter phrase -> not_job_related -------------------
    # (subject, sender name, Reply-To name, List-Id only; body/HTML/snippet are not searched)
    case("LinkedIn alert subject (LinkedIn sender rule)", 0, False, category=N, frm="LinkedIn <jobs-noreply@linkedin.com>",
         subject="Jobs you may be interested in", plain="Data Analyst at Initech\nView job"),
    case("Indeed alert subject", 1, False, frm="Indeed <alert@indeed.com>",
         subject="Job Alert: Python Developer in Austin", plain="12 new results"),
    case("alert phrase only in body (not searched)", 5, False, frm="Glassdoor <noreply@glassdoor.com>",
         subject="Your weekly picks", plain="Here are recommended jobs based on your profile."),
    case("new jobs for you", 1, False, frm="ZipRecruiter <alerts@ziprecruiter.com>",
         subject="New jobs for you in Seattle", plain="See them now."),
    case("'jobs matching' only in body (not searched)", 5, False, frm="Monster <noreply@monster.com>",
         subject="Weekly update", plain="5 jobs matching 'data analyst' were posted."),
    case("alert phrase only in HTML part (not searched)", 5, False, frm="Board <hello@jobboard.example>",
         subject="Your digest", plain="View this email in your browser.",
         html="<p>Jobs you may be <b>interested in</b></p>"),
    case("plural in sender name (LinkedIn sender rule)", 0, False, category=N, frm="LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>",
         subject="Software Engineer at Acme", plain="See more"),
    case("alert in List-Id", 1, False, frm="Digest <digest@board.example>",
         subject="Daily digest", plain="Today's picks",
         headers={"List-Id": "Job Alert <jobalert.board.example>"}),
    case("alert sent from a platform domain (rule 1 wins)", 1, False,
         frm="Acme Careers <no-reply@jobs.lever.co>", subject="New jobs for you at Acme",
         plain="Three openings match your interests."),
    case("alert that also says 'your application' (rule 1 wins)", 1, False,
         frm="Dice <alerts@dice.com>", subject="Recommended jobs",
         plain="Boost your application with a new resume template."),
    case("real confirmation with job-alert footer", 3, True, frm="Acme Careers <careers@acme.example>",
         subject="Thank you for applying", plain="We got it.\n\nWant more? Create a job alert."),
    case("greenhouse rejection with job-alert footer", 2, True,
         frm="Acme <no-reply@us.greenhouse-mail.io>", subject="Update on your application",
         plain="We will move forward with other candidates.\nSign up for job alerts."),
    case("upper-case JOB ALERT", 1, False, frm="CareerBuilder <alerts@careerbuilder.com>",
         subject="JOB ALERT - 4 NEW MATCHES", plain="See matches"),
    case("alert phrase split across body lines (not searched)", 5, False, frm="Board <alerts@board.example>",
         subject="Picks", plain="Jobs you may be\ninterested in:\n- Analyst"),
    case("alert in Reply-To name", 1, False, frm="Board <noreply@board.example>",
         subject="Hello", plain="Some listings",
         headers={"Reply-To": "Recommended Jobs <picks@board.example>"}),
    case("HTML-only alert with &nbsp; (not searched)", 5, False, frm="Board <noreply@board.example>",
         subject="Today", html="<html><body><p>Recommended&nbsp;jobs</p></body></html>"),
    case("Dice newsletter 'jobs matching'", 1, False, frm="Dice <news@dice.com>",
         subject="This week's jobs matching your skills", plain="Click to browse"),
    case("bootcamp newsletter", 1, False, frm="Code Camp <news@codecamp.example>",
         subject="Alumni: jobs matching your track", plain="Plus our new course lineup."),
    case("alert phrase split by HTML tags (not searched)", 5, False, frm="Board <noreply@board.example>",
         subject="Fresh picks", plain="", html="<b>Recommended</b> <i>jobs</i> for you"),
    case("recruiter who mentions a job alert (body only)", 5, True, frm="Sam Lee <sam@talentco.example>",
         subject="Quick question", plain="I found your profile through a job alert. Free to chat?"),

    # --- 2. hiring platform sender -> job_related ------------------------------
    case("greenhouse.io sender", 2, True, frm="Acme <no-reply@greenhouse.io>",
         subject="Your application to Acme", plain="Received."),
    case("greenhouse-mail.io subdomain", 2, True, frm="Acme <noreply@us.greenhouse-mail.io>",
         subject="Acme - next steps", plain="Hi there"),
    case("lever.co subdomain", 2, True, frm="Initech <no-reply@hire.lever.co>",
         subject="Initech", plain="Hello"),
    case("myworkday.com", 2, True, frm="Globex <globex@myworkday.com>",
         subject="Workday account created", plain="Welcome"),
    case("ashbyhq.com", 2, True, frm="Startup <no-reply@ashbyhq.com>", subject="Hi", plain="Hello"),
    case("smartrecruiters.com", 2, True, frm="Umbrella <noreply@smartrecruiters.com>",
         subject="Status", plain="Hello"),
    case("icims.com subdomain", 2, True, frm="Hooli <careers@hooli.icims.com>",
         subject="Hello", plain="Hi"),
    case("jobvite.com", 2, True, frm="Vandelay <notification@jobvite.com>",
         subject="Update", plain="Hi"),
    case("taleo.net with display name", 2, True, frm="Oracle Recruiting <noreply@taleo.net>",
         subject="Update", plain="Hi"),
    case("platform only in Reply-To", 2, True, frm="Acme Talent <talent@acme.example>",
         subject="Hello", plain="Hi", headers={"Reply-To": "no-reply@hire.lever.co"}),
    case("platform only in Return-Path", 2, True, frm="Acme <jobs@acme.example>",
         subject="Update", plain="hello",
         headers={"Return-Path": "<bounces+123@mail.greenhouse.io>"}),
    case("platform only in Message-ID", 2, True, frm="HR <hr@acme.example>",
         subject="Hello", plain="Hi", headers={"Message-ID": "<abc123@mail.myworkday.com>"}),
    case("platform only in List-Unsubscribe URL", 2, True, frm="Talent <talent@startup.example>",
         subject="Hello", plain="Hi",
         headers={"List-Unsubscribe": "<https://jobs.ashbyhq.com/unsubscribe?x=1>"}),
    case("platform only in Sender header", 2, True, frm="Umbrella <jobs@umbrella.example>",
         subject="Hello", plain="Hi", headers={"Sender": "notifications@smartrecruiters.com"}),
    case("lookalike notgreenhouse.io", 5, False, frm="News <hr@notgreenhouse.io>",
         subject="Quarterly newsletter", plain="Our product update."),
    case("lookalike greenhouse.io.evil.example", 5, False,
         frm="Support <a@greenhouse.io.evil.example>", subject="Verify", plain="Verify your account"),
    case("platform link only in body", 5, False, frm="Pat <pat@gmail.example>",
         subject="Check this out", plain="https://boards.greenhouse.io/acme/jobs/1 looks cool"),
    case("platform's own marketing mail", 2, False, frm="Greenhouse <marketing@greenhouse.io>",
         subject="Webinar: trends in talent", plain="Register now"),
    case("upper-case platform address", 2, True, frm="Initech <No-Reply@Hire.Lever.CO>",
         subject="Hi", plain="Hello"),
    case("workday password reset", 2, True, frm="Globex <globex@myworkday.com>",
         subject="Reset your password", plain="Click the link"),

    # --- 3. strong application phrase -> job_related ---------------------------
    case("thank you for applying", 3, True, frm="Acme <careers@acme.example>",
         subject="Thank you for applying to Acme", plain="We'll be in touch."),
    case("thanks for applying", 3, True, frm="Initech <jobs@initech.example>",
         subject="Thanks for applying!", plain="Hi"),
    case("received your application", 3, True, frm="Globex <hr@globex.example>",
         subject="Data Analyst", plain="We have received your application for Data Analyst."),
    case("application received", 3, True, frm="Hooli <hr@hooli.example>",
         subject="Application received - Job #123", plain="Hi"),
    case("rejection", 3, True, frm="Acme <hr@acme.example>", subject="Update",
         plain="Unfortunately we have decided to move forward with other candidates."),
    case("not moving forward", 3, True, frm="Acme <hr@acme.example>", subject="Update",
         plain="We are not moving forward with your candidacy."),
    case("schedule an interview", 3, True, frm="Jo <jo@acme.example>", subject="Next steps",
         plain="We'd like to schedule an interview with you."),
    case("online assessment", 3, True, frm="HackerRank <no-reply@hackerrank.example>",
         subject="Your online assessment from Acme", plain="Good luck"),
    case("coding assessment", 3, True, frm="Acme <hr@acme.example>",
         subject="Coding assessment invitation", plain="Link inside"),
    case("upper-case phrase", 3, True, frm="Acme <hr@acme.example>",
         subject="THANK YOU FOR APPLYING", plain="Hi"),
    case("curly apostrophe", 3, True, frm="Acme <hr@acme.example>", subject="Hi",
         plain="We\u2019ve received your application."),
    case("phrase broken across lines", 3, True, frm="Acme <hr@acme.example>", subject="Hi",
         plain="Thank you for\napplying to Acme."),
    case("phrase only in HTML part", 3, True, frm="Acme <hr@acme.example>", subject="Hi",
         plain="View in browser", html="<p>Thanks for applying to Acme</p>"),
    case("HTML-only phrase split by tag", 3, True, frm="Acme <hr@acme.example>", subject="Hi",
         html="<p>Thank you for <b>applying</b></p>"),
    case("plural 'your applications'", 3, True, frm="Acme <hr@acme.example>",
         subject="Update on your applications", plain="Hi"),
    case("credit card application", 3, False, frm="Bank <noreply@bank.example>",
         subject="Card update", plain="Your application for a credit card has been approved."),
    case("university admission", 3, False, frm="Admissions <admit@uni.example>",
         subject="MSc program", plain="Thank you for applying to the Fall 2027 MSc program."),
    case("apartment rental", 3, False, frm="Leasing <office@apts.example>", subject="Unit 4B",
         plain="We received your application for unit 4B."),
    case("RFC 2047 encoded subject", 3, True, frm="Acme <hr@acme.example>",
         subject="=?UTF-8?Q?Thank_you_for_applying?=", plain="Hi"),
    case("phrase only in snippet (no text part)", 3, True, frm="Initech <hr@initech.example>",
         subject="Hi", snippet="Thanks for applying to Initech"),
    case("scheduling link from recruiter", 3, True, frm="Sam <sam@acme.example>",
         subject="Next steps", plain="Please use this link to schedule an interview."),
    case("'not moving forward' about a project", 3, False, frm="Kim <kim@work.example>",
         subject="Re: Q3 plan", plain="Heads up, the migration is not moving forward this quarter."),

    # --- 4. weak job word -> unsure --------------------------------------------
    case("recruiter InMail (LinkedIn sender rule)", 0, True, category=U, frm="LinkedIn <inmail-hit-reply@linkedin.com>",
         subject="Sam sent you a message", plain="I'm a recruiter at Acme."),
    case("role at a startup", 4, True, frm="Agency <alex@agency.example>",
         subject="Exciting role at a fintech", plain="Interested?"),
    case("open position", 4, True, frm="Lee <lee@acme.example>", subject="Open position",
         plain="We have an opening on our team."),
    case("company newsletter: we're hiring", 4, False, frm="Acme <news@acme.example>",
         subject="Acme monthly", plain="We're hiring! Plus product news."),
    case("podcast interview", 4, False, frm="Pod <hello@pod.example>",
         subject="New episode", plain="This week's interview with a chef."),
    case("plural roles in newsletter", 4, False, frm="Acme <news@acme.example>",
         subject="Acme monthly", plain="New roles opened in Berlin."),
    case("plural interviews", 4, True, frm="Coordinator <coord@acme.example>",
         subject="Next week", plain="Your interviews are confirmed for Tuesday."),
    case("GPS position", 4, False, frm="Tracker <app@gps.example>",
         subject="Location", plain="Your device position was updated."),
    case("weak word only in HTML", 4, True, frm="Acme <hr@acme.example>", subject="Hi",
         html="<p>Your recruiter will reach out.</p>"),
    case("hiring manager follow-up", 4, True, frm="Dana <dana@acme.example>",
         subject="Great talking", plain="Following up after our interview yesterday."),
    case("role-playing game", 4, False, frm="Store <deals@games.example>",
         subject="Sale", plain="Role-playing games 50% off."),
    case("recruiter in subject", 4, True, frm="Pat <pat@agency.example>",
         subject="Recruiter call tomorrow", plain="10am works?"),
    case("company blog hiring", 4, False, frm="Blog <blog@acme.example>",
         subject="Acme is hiring engineers", plain="Read our post."),
    case("interview confirmation", 4, True, frm="Recruiting <recruiting@acme.example>",
         subject="Interview confirmation", plain="See you Monday."),
    case("waitlist position", 4, False, frm="App <hi@app.example>",
         subject="Update", plain="Your position in the waitlist is 42."),

    # --- 5. nothing matched -> not_job_related ---------------------------------
    case("shop receipt", 5, False, frm="Shop <orders@shop.example>",
         subject="Your receipt", plain="Total $12.99"),
    case("bank statement", 5, False, frm="Bank <noreply@bank.example>",
         subject="Statement ready", plain="Your statement is available."),
    case("friend dinner", 5, False, frm="Max <max@mail.example>",
         subject="Dinner?", plain="Tacos on Friday?"),
    case("tech newsletter", 5, False, frm="Weekly <news@tech.example>",
         subject="This week in Rust", plain="Release notes and links."),
    case("empty subject and body", 5, False, frm="someone@x.example", subject="", plain=""),
    case("non-English encoded subject", 5, False, frm="Yuki <y@mail.example>",
         subject="=?UTF-8?B?44GT44KT44Gr44Gh44Gv?=", plain="\u5143\u6c17\uff1f"),
    case("word-boundary negatives", 5, False, frm="Ops <ops@work.example>",
         subject="Control panel", plain="Composition of the patrol group changed."),
    case("made-up product name 'Hiringly'", 5, False, frm="Hiringly <hello@hiringly.example>",
         subject="Try Hiringly", plain="The new app."),
    case("'interviewing' is not a listed form", 5, True, frm="Acme <hr@acme.example>",
         subject="Thanks", plain="Thanks for interviewing with us yesterday."),
    case("GitHub notification", 5, False, frm="GitHub <notifications@github.example>",
         subject="[repo] PR #4 merged", plain="Merged."),
    case("dentist appointment", 5, False, frm="Clinic <desk@clinic.example>",
         subject="Appointment reminder", plain="Tomorrow 9am."),
    case("utility bill", 5, False, frm="Power <bill@power.example>",
         subject="Bill due", plain="$80 due on the 3rd."),
    case("flight confirmation", 5, False, frm="Air <noreply@air.example>",
         subject="Booking confirmed", plain="Seat 14C."),
    case("school newsletter", 5, False, frm="School <office@school.example>",
         subject="December news", plain="Winter concert."),
    case("shipping notice", 5, False, frm="Ship <track@ship.example>",
         subject="Out for delivery", plain="Arriving today."),
    case("password reset elsewhere", 5, False, frm="Site <noreply@site.example>",
         subject="Reset your password", plain="Click the link."),
    case("spam prize", 5, False, frm="Prize <win@spam.example>",
         subject="You won!", plain="Claim now."),
    case("'apply now' is not a listed phrase", 5, False, frm="Bank <promo@bank.example>",
         subject="Apply now", plain="Get our new card."),
    case("'order has been received'", 5, False, frm="Shop <orders@shop.example>",
         subject="Order received", plain="Your order has been received."),
    case("vendor whitepaper on applicant tracking", 5, False, frm="Vendor <mkt@vendor.example>",
         subject="Whitepaper", plain="Modern applicant tracking explained."),
    case("'positional' is not 'position'", 5, False, frm="PyWeekly <news@py.example>",
         subject="Tips", plain="Use positional-only arguments."),
    case("streaming service", 5, False, frm="Stream <hi@stream.example>",
         subject="New this week", plain="Three new shows."),
    case("bounce notice", 5, False, frm="Mail Delivery Subsystem <mailer-daemon@mail.example>",
         subject="Delivery Status Notification", plain="Address not found.",
         headers={"Auto-Submitted": "auto-replied"}),
]


class CheckRulesTest(unittest.TestCase):
    def test_there_are_100_cases(self):
        self.assertEqual(len(CASES), 100)

    def test_rules_file_loads(self):
        rules = load_rules()
        self.assertIn("job alert", rules["alert_phrases"])
        self.assertIn("greenhouse.io", rules["platforms"])

    def test_each_case(self):
        for c in CASES:
            with self.subTest(c["name"]):
                result = check(parse_message(c["message"]))
                self.assertEqual((result.rule, result.category),
                                 (c["rule"], c["category"]), result.reason)
                self.assertTrue(result.reason)


UNSUB = {"List-Unsubscribe": "<https://news.example/unsub>"}


def parsed(frm, subject, plain="Hello", headers=None):
    return parse_message(mail(frm=frm, subject=subject, plain=plain, headers=headers))


class HandshakeRulesTest(unittest.TestCase):
    FROM = "Handshake <handshake@notifications.joinhandshake.com>"

    def test_job_ad_subjects_are_not_job_related(self):
        for subject in (
            "New Software Engineer I at Relativity Space",
            "New Software Engineering Intern  at MKS, inc.",
            "Keisuke, Taskdesk sees you as a top applicant for Software Engineer",
            "Flexible jobs near you this week",
        ):
            with self.subTest(subject):
                result = check(parsed(self.FROM, subject, plain="A great role for you."))
                self.assertEqual((result.rule, result.category), (0, N), result.reason)

    def test_reason_names_the_conditions(self):
        result = check(parsed(self.FROM, "New Software Developer at Epic"))
        self.assertEqual(result.reason,
                         "sender rule joinhandshake.com: subject starts with 'new' and contains 'at'")

    def test_not_ads(self):
        for subject in ("Newsletter at a glance", "News at Handshake", "New feature for you",
                        "Your data at rest"):
            with self.subTest(subject):
                self.assertNotEqual(check(parsed(self.FROM, subject)).rule, 0)

    def test_other_mail_uses_normal_rules_without_bulk_filter(self):
        result = check(parsed(self.FROM, "Jordan Lee from Contoso sent you a message",
                              plain="I have a role you might like.", headers=UNSUB))
        self.assertEqual((result.rule, result.category), (4, U), result.reason)
        result = check(parsed(self.FROM, "Application sent to Northwind Labs",
                              plain="Track your application here.", headers=UNSUB))
        self.assertEqual((result.rule, result.category), (3, J), result.reason)
        result = check(parsed("x@g.joinhandshake.com", "Have goals for 2027?", plain="Win $1K"))
        self.assertEqual((result.rule, result.category), (5, N), result.reason)


class LinkedInRulesTest(unittest.TestCase):
    def test_table(self):
        for subject, expected in (
            ("Your application was sent to Acme", J),
            ("Sam sent you a message", U),
            ("You have 2 new messages", U),
            ("You have 2 new invitations", N),
            ("Software Engineer Intern: Microsoft hired near you", N),
        ):
            with self.subTest(subject):
                result = check(parsed("LinkedIn <messages-noreply@linkedin.com>", subject,
                                      plain="A recruiter viewed your role."))
                self.assertEqual((result.rule, result.category), (0, expected), result.reason)

    def test_lookalike_domain_is_not_matched(self):
        self.assertNotEqual(check(parsed("x@notlinkedin.com", "Trending posts")).rule, 0)


class BulkFilterTest(unittest.TestCase):
    def test_weak_word_with_list_unsubscribe_is_not_job_related(self):
        result = check(parsed("news@nytimes.example", "Extra Credit",
                              plain="Read our interview.", headers=UNSUB))
        self.assertEqual((result.rule, result.category), (6, N))
        self.assertEqual(result.reason,
                         "job word 'interview' in body, but bulk mail (List-Unsubscribe)")

    def test_weak_word_without_list_unsubscribe_stays_unsure(self):
        result = check(parsed("no-reply@leetcode.example", "Weekly Digest", plain="Interview prep"))
        self.assertEqual((result.rule, result.category), (4, U))

    def test_strong_phrase_with_list_unsubscribe_is_still_job_related(self):
        result = check(parsed("hr@acme.example", "Hi", plain="Thanks for applying!", headers=UNSUB))
        self.assertEqual((result.rule, result.category), (3, J))


class SenderRulesConfigTest(unittest.TestCase):
    def load(self, entry):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sender_rules.json"
            path.write_text(json.dumps({"senders": [entry]}), encoding="utf-8")
            return load_sender_rules(path)

    def test_bad_result_raises(self):
        with self.assertRaises(ValueError):
            self.load({"sender_ends_with": "x.com", "otherwise": "maybe"})
        with self.assertRaises(ValueError):
            self.load({"sender_ends_with": "x.com",
                       "subject_rules": [{"contains": ["a"], "result": "jobish"}]})

    def test_rule_without_conditions_raises(self):
        with self.assertRaises(ValueError):
            self.load({"sender_ends_with": "x.com",
                       "subject_rules": [{"result": "unsure"}]})

    def test_defaults(self):
        [sender] = self.load({"sender_ends_with": "@X.com"})
        self.assertEqual((sender.sender_ends_with, sender.otherwise, sender.bulk_filter),
                         ("x.com", "normal_rules", True))


def summary() -> None:
    """Print how the rules did on the 100 cases."""
    per_rule: Counter = Counter()
    wrong = []
    for c in CASES:
        result = check(parse_message(c["message"]))
        per_rule[result.rule] += 1
        handled_as_job = result.category in (J, U)  # process() treats unsure as job_related
        if handled_as_job != c["truly_job"]:
            wrong.append((c["name"], result))
    print("Cases per rule:", dict(sorted(per_rule.items())))
    print(f"Agree with a human reader: {len(CASES) - len(wrong)}/{len(CASES)}")
    for name, result in wrong:
        print(f"  - {name}: {result.category.value} (rule {result.rule}: {result.reason})")


if __name__ == "__main__":
    summary()
    unittest.main(argv=sys.argv[:1])
