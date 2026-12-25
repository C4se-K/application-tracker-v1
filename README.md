# Application Tracker

A local daemon that reads your Gmail and turns job-application emails into tracked tickets, with no manual entry.

A confirmation email creates a ticket, later emails in the same thread update it, and a local dashboard shows which applications need a reply. Gmail access is read-only, and everything stays on your machine.

## How it works

```mermaid
flowchart LR
    G["Gmail API<br/>read-only"] --> S["sync.py"]
    S --> M["main.py<br/>every 30 min"]
    M --> P["process.py<br/>parse, check, update_ticket"]
    P --> D[("SQLite")]
    D --> W["web.py<br/>dashboard on 127.0.0.1"]
```

1. **Sync:** fetch every message added since the last run, using Gmail's history ID.
2. **Classify:** `check()` applies rules from `rules.json` and `sender_rules.json`; the first match wins:
   - per-sender subject rules (Handshake, LinkedIn)
   - job-alert phrase in the subject or sender → not job-related
   - hiring-platform sender, or a phrase like "thank you for applying" → job-related
   - a weak word like "interview" → unsure, unless it's bulk mail
3. **Update tickets:** job-related and unsure emails join their Gmail thread's ticket, or start one. Rejection and interview phrases set the ticket's state.
4. **Show:** the dashboard lists tickets with their emails, update history and Gmail links, plus an error log.

## Design decisions

- **No lost or duplicated mail.** The history ID is saved only after a run finishes processing, so a crash re-fetches instead of skipping, and already-stored emails are skipped.
- **One bad email doesn't block the run.** It's logged with its traceback and the batch continues.
- **State is derived, not overwritten.** A ticket's state is the newest row of an append-only update log.
- **Rules first, leaning toward "yes".** A junk ticket is visible; a missed email is gone. The per-sender rules came from testing on a real inbox, where most noise turned out to be Handshake and LinkedIn job ads.

More detail on the rules, data model and decisions: [docs/DESIGN.md](docs/DESIGN.md).

## Accuracy

On the newest 200 emails of one real inbox, the rules created 4 tickets, 3 of them real (27 before the per-sender rules). Missed emails haven't been counted yet; a labeled evaluation with a held-out set is planned.

## Setup

Python 3.10+. Default paths in `config.json` are for Windows.

```
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

In the Google Cloud console: enable the Gmail API, set up an External consent screen with yourself as a test user and the `gmail.readonly` scope, create a **Desktop app** OAuth client, and save its JSON at `credentials_path` from `config.json`.

```
python -m tracker.login      # sign in once
python -m tracker.main       # sync every 30 minutes (--once, --db FILE)
python -m tracker.web        # dashboard at http://127.0.0.1:5000
```

To see the dashboard without Gmail: `python -m scripts.seed_demo`, then `python -m tracker.web --db demo.db`.

Tests: `python -m unittest`

## Limitations

- Unsure emails become tickets; the manual review list isn't built yet.
- Company and title are the first email's sender name and subject.
- Matching is by Gmail thread only, so a rejection in a new thread becomes a new ticket.
- Rules are tuned on one inbox.
- In Google's Testing mode, the sign-in expires every 7 days.
