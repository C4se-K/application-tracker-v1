# Application Tracker

A local daemon that reads your Gmail and turns job-application emails into tracked tickets on a dashboard, with no manual entry.

An application confirmation creates a ticket. Later emails in the same thread are added to it, and a rejection or an interview invite changes its state. A local web page shows every application, what happened to it, and which ones need a reply.

Everything runs on your own machine. Gmail access is read-only, and no email content leaves the computer.



## How it works

```mermaid
flowchart LR
    G["Gmail API<br/>read-only"] --> S["sync.py<br/>new mail since the<br/>last history ID"]
    S --> M["main.py<br/>every 30 minutes,<br/>oldest first"]
    M --> P["process.py<br/>parse, check,<br/>update_ticket"]
    P --> D[("SQLite<br/>in AppData")]
    M -- "run log, errors" --> D
    D --> W["web.py<br/>dashboard on 127.0.0.1"]
    W -- "handled button" --> D
```

1. **Sync.** `sync.py` asks Gmail for every message added since the last successful run, using Gmail's history ID as an exact position. Spam and sent mail are included; drafts are not. If there is no usable history ID (first run, or Gmail rejects an old one), it fetches the newest `fallback_email_count` messages instead.
2. **Classify.** `process.py` flattens each message into plain fields, converting HTML to text when there's no plain-text part, then `check()` decides whether it is job-related. The first matching rule wins:

   | Rule | Check | Result |
   | --- | --- | --- |
   | 0 | The sender has its own rules in `sender_rules.json` (Handshake, LinkedIn) | Its subject rules decide, or it falls through to rules 1 to 5 |
   | 1 | Job-alert phrase in the subject or sender headers (never the body) | Not job-related |
   | 2 | Sent from a hiring platform (Greenhouse, Lever, Workday, ...) | Job-related |
   | 3 | Strong application phrase ("thank you for applying", ...) | Job-related |
   | 4 | Weak job word ("interview", "role", ...) | Unsure |
   | 6 | ...but the email is bulk mail (`List-Unsubscribe` header) | Not job-related |
   | 5 | Nothing matched | Not job-related |

3. **Update tickets.** Job-related and unsure emails are stored. An email joins the ticket of an earlier email in its Gmail thread, or starts a new ticket. Its state comes from a few phrases: rejection phrases set `rejected`, interview and assessment phrases set `action_needed`, anything else `waiting`. An email that is already stored is skipped, so processing the same mail twice changes nothing.
4. **Show.** `web.py` serves a local dashboard: the ticket list (sortable by last update or state), each ticket's emails and update history with links into Gmail, an error log, and a handled button that moves an action-needed ticket back to waiting.

### Data model

| Table | Holds |
| --- | --- |
| `scrape_runs` | One row per sync: start and end history ID, times, emails fetched, success or the error |
| `process_errors` | One row per email that failed to process, with its traceback and an audited flag |
| `tickets` | One row per application: company, title, first created |
| `update_log` | Every state change, caused by an email or by you; rows are only ever added |
| `emails` | The stored job-related emails, each linked to a ticket |
| `ticket_status` (view) | Each ticket's current state, read from its newest `update_log` row |

## Design decisions

- **Gmail's history ID, not a time cutoff, marks where the last sync stopped.** Date cutoffs miss or repeat emails at the edges; the history ID is an exact position in the mailbox's change log.
- **The history ID is saved only after a run finishes processing.** A crash halfway through re-fetches the same emails on the next run instead of skipping them, and already-stored emails are skipped, so nothing is lost or stored twice.
- **One failing email doesn't fail the run.** It is logged with its traceback, and the rest of the batch continues. Otherwise one email that always crashes would block every later run.
- **State is derived, never overwritten.** A ticket's state is the newest row of an append-only update log, so its full history survives and the two can't disagree.
- **Rules before an LLM, leaning toward "yes".** Rules show exactly why they decided something and set the baseline any model has to beat. A wrong "yes" is a visible junk ticket; a wrong "no" loses an email without a trace, so ambiguous mail is kept.
- **Rules came from a real inbox.** Testing on real mail showed most noise was Handshake and LinkedIn job ads, not the cases the made-up tests covered. That led to per-sender rules, with Handshake handled as a drop-list of known ad patterns, so an unfamiliar Handshake message goes through the normal rules instead of being dropped outright.
- **Private by design.** Read-only Gmail scope, credentials and database stored outside the repository, and a dashboard that only listens on `127.0.0.1`.

## Accuracy

On the newest 200 emails of one real inbox (heavy on Handshake and LinkedIn), the current rules created 4 tickets, 3 of them real job emails. The same 200 emails produced 27 tickets before the per-sender rules. Missed job emails among the dropped ones have not been counted yet.

A full evaluation is planned: about 500 hand-labeled real emails, split into a tuning half and a held-out half, with recall and precision reported on the held-out half only.

## Setup

Requires Python 3.10 or newer (developed on 3.13). The default paths in `config.json` are for Windows.

### 1. Install

```
git clone <this repo>
cd application-tracker
python -m venv .venv
.venv\Scripts\Activate.ps1        # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Create Google credentials

In the [Google Cloud console](https://console.cloud.google.com/):

1. Create a project and enable the **Gmail API**.
2. Set up the OAuth consent screen: audience **External**, add your own Gmail address as a **test user**, and add the scope `https://www.googleapis.com/auth/gmail.readonly`.
3. Create an OAuth client of type **Desktop app** and download its JSON file.
4. Save it at the `credentials_path` from `config.json` (by default `%APPDATA%\application-tracker\credentials.json`).

While the app stays in Testing mode, Google expires the sign-in after 7 days and the browser sign-in opens again on the next run.

### 3. Configure

`config.json`, in the repository root:

| Key | Meaning |
| --- | --- |
| `db_path` | The SQLite database |
| `credentials_path` | The OAuth client JSON from step 2 |
| `token_path` | Where the sign-in token is saved after the first login |
| `fallback_email_count` | How many of the newest emails to fetch when there's no usable history ID |
| `loop_interval_seconds` | Time between syncs (1800 = 30 minutes) |

Environment variables such as `%APPDATA%` are expanded. The classification lists live in `rules.json` (alert phrases, hiring-platform domains, strong phrases, weak words) and `sender_rules.json` (per-sender subject rules), so rules can change without touching code.

### 4. Run

```
python -m tracker.login            # first sign-in; prints the account and its history ID
python -m tracker.main             # sync every loop_interval_seconds; Ctrl+C to stop
python -m tracker.main --once      # one sync, then exit
python -m tracker.web              # dashboard at http://127.0.0.1:5000
```

Both `tracker.main` and `tracker.web` take `--db <file>` to use a different database, for example a test copy. `tracker.web` also takes `--port`.

### Try the dashboard without Gmail

```
python -m scripts.seed_demo        # writes demo.db with made-up tickets
python -m tracker.web --db demo.db
```

The demo data is written straight into the database; it does not go through the classifier yet.

## Project structure

```
tracker/
  main.py       the daemon loop and run logging
  sync.py       Gmail sync by history ID, with the newest-N fallback and retries
  process.py    parsing, check() and update_ticket()
  db.py         schema and every database read and write
  login.py      Gmail OAuth sign-in
  web.py        the Flask dashboard (templates/ and static/)
scripts/
  seed_demo.py  fills demo.db for the dashboard
  check_parse.py  checks the parser on your newest emails (writes nothing)
  diagnose.py   read-only report of which rule made each ticket
tests/          unit tests, run with fakes; no Gmail access needed
config.json     paths and intervals
rules.json      phrase and domain lists for check()
sender_rules.json  per-sender rules for check()
```

## Tests

```
python -m unittest
```

83 tests cover the database schema and its constraints, sync (the history path and every fallback), the daemon loop and its error handling, parsing, every classification rule with 100 made-up emails, ticket updates, and the dashboard's API. `python -m tests.test_check` prints how the 100 made-up emails were classified.

## Known limitations

- **Unsure emails become tickets.** The manual review list exists on the dashboard but has no back end yet.
- **Company and title are placeholders:** the sender name and subject of a ticket's first email.
- **Matching is by Gmail thread only,** so a reply that starts a new thread, common for rejections, becomes a new ticket.
- **The rules are tuned on one inbox.** Handshake messages with no job words (for example "X sent you 2 new messages") are dropped, and newsletters without a `List-Unsubscribe` header can still get through.
- **The state phrases are a short fixed list,** so many interview invites stay `waiting`.
- **After a long gap,** if Gmail rejects the saved history ID, only the newest `fallback_email_count` emails are fetched and older ones in the gap are missed.
- **Some antivirus HTTPS scanning** (for example Avast) can make the Google sign-in fail. Excluding Python from HTTPS scanning fixes it.

## Roadmap

- Manual review: assign an unsure email to a ticket, create one, or ignore it
- Company and role extraction, and matching by company plus role
- A local LLM for the emails the rules can't decide, measured against the rules
- A demo mode that runs made-up emails through the real pipeline
- The labeled accuracy evaluation above
- A desktop notification when something needs a reply or the sign-in expires
