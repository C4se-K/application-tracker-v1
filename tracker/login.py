"""Sign in to Gmail (read-only) and print the account's email address and history ID.

File locations come from config.json (project root):
``credentials_path`` is the OAuth client of type "Desktop app" downloaded from
Google Cloud Console, and ``token_path`` is where the resulting token is cached.
Environment variables such as %APPDATA% in the paths are expanded.
"""

import os
import sys
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from .db import load_config

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def _config_path(key: str) -> Path:
    raw = load_config()[key]
    path = Path(os.path.expandvars(os.path.expanduser(raw)))
    if "%" in str(path) or "$" in str(path):
        raise ValueError(f"Unexpanded environment variable in {key}: {raw}")
    return path


CREDENTIALS_PATH = _config_path("credentials_path")
TOKEN_PATH = _config_path("token_path")


def load_token() -> Credentials | None:
    """Return cached credentials, or None if there are none usable."""
    if not TOKEN_PATH.exists():
        return None
    try:
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    except (ValueError, OSError) as exc:
        print(f"Ignoring unreadable token file ({exc}).", file=sys.stderr)
        return None
    # A token granted for different scopes must not be reused.
    if not creds.has_scopes(SCOPES) or set(creds.scopes or []) != set(SCOPES):
        print("Cached token has different scopes; signing in again.", file=sys.stderr)
        return None
    return creds


def sign_in() -> Credentials:
    """Run the browser-based OAuth flow."""
    if not CREDENTIALS_PATH.exists():
        sys.exit(f"OAuth client file not found: {CREDENTIALS_PATH}")
    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
    return flow.run_local_server(port=0)


def save_token(creds: Credentials) -> None:
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(creds.to_json(), encoding="utf-8")


def get_credentials() -> Credentials:
    creds = load_token()

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            save_token(creds)
            return creds
        except RefreshError as exc:
            print(f"Token refresh failed ({exc}); signing in again.", file=sys.stderr)

    creds = sign_in()
    save_token(creds)
    return creds


def main() -> None:
    creds = get_credentials()
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    profile = service.users().getProfile(userId="me").execute()
    print(f"Email address: {profile['emailAddress']}")
    print(f"History ID:    {profile['historyId']}")


if __name__ == "__main__":
    main()
