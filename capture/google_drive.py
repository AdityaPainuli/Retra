"""
Read-only Google Drive access for meeting transcripts, for any number of
Google accounts.

`python main.py drive-connect` opens Google's consent page in the browser
and listens on a loopback port for the answer (OAuth for installed apps,
with PKCE). One OAuth client (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET in
.env, a "Desktop app" client from Google Cloud) serves every account; each
account's refresh token is kept in data/google_tokens.json, readable only by
you. Scope is drive.readonly: Retra never changes a file.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from config.settings import DATA_DIR

TOKENS_PATH = DATA_DIR / "google_tokens.json"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
SCOPES = "openid email https://www.googleapis.com/auth/drive.readonly"
TIMEOUT = 30
MAX_EXPORT_BYTES = 5_000_000


class DriveError(Exception):
    pass


def _client() -> tuple[str, str]:
    cid, secret = os.environ.get("GOOGLE_CLIENT_ID"), os.environ.get("GOOGLE_CLIENT_SECRET")
    if not cid or not secret:
        raise DriveError("Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env (a 'Desktop app' OAuth "
                         "client from Google Cloud > APIs & Services > Credentials, with the Drive API enabled)")
    return cid, secret


def _post(url: str, data: dict) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise DriveError(f"Google refused ({e.code}): {e.read().decode(errors='replace')[:300]}") from e


def _load_tokens(path: Optional[Path] = None) -> dict:
    path = path or TOKENS_PATH
    return json.loads(path.read_text()) if path.exists() else {}


def _save_tokens(tokens: dict, path: Optional[Path] = None):
    path = path or TOKENS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp creates the file 0600, so tokens are never readable by others.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(tokens, indent=2))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def accounts(path: Optional[Path] = None) -> list[str]:
    return sorted(_load_tokens(path))


def connect(open_browser=webbrowser.open) -> str:
    """Run the consent flow for one account and save its refresh token.
    Returns the account's email."""
    cid, secret = _client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] == state:
                result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("Retra: you can close this tab.".encode())

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_port}"
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": SCOPES,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        "access_type": "offline", "prompt": "consent select_account",
    })
    print(f"Opening Google sign-in. If no browser opens, visit:\n{url}\n")
    open_browser(url)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    thread.join(timeout=300)
    server.server_close()
    if "code" not in result:
        raise DriveError(f"No answer from Google ({result.get('error', 'timed out')})")

    tok = _post(TOKEN_URL, {"code": result["code"], "client_id": cid, "client_secret": secret,
                            "redirect_uri": redirect, "grant_type": "authorization_code",
                            "code_verifier": verifier})
    if "refresh_token" not in tok:
        raise DriveError("Google sent no refresh token; remove Retra at myaccount.google.com/permissions and retry")
    req = urllib.request.Request(USERINFO_URL, headers={"Authorization": f"Bearer {tok['access_token']}"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        email = json.loads(r.read())["email"].lower()
    tokens = _load_tokens()
    tokens[email] = {"refresh_token": tok["refresh_token"], "connected_at": datetime.now().isoformat(timespec="seconds")}
    _save_tokens(tokens)
    return email


def disconnect(email: str) -> bool:
    tokens = _load_tokens()
    if tokens.pop(email.lower(), None) is None:
        return False
    _save_tokens(tokens)
    return True


class Drive:
    """One connected account."""

    def __init__(self, email: str, tokens_path: Optional[Path] = None):
        entry = _load_tokens(tokens_path).get(email.lower())
        if not entry:
            raise DriveError(f"{email} isn't connected: run `python main.py drive-connect`")
        self.email = email.lower()
        self._refresh = entry["refresh_token"]
        self._access: Optional[str] = None
        self._expires = 0.0

    def _token(self) -> str:
        if not self._access or time.time() > self._expires - 60:
            cid, secret = _client()
            tok = _post(TOKEN_URL, {"client_id": cid, "client_secret": secret,
                                    "refresh_token": self._refresh, "grant_type": "refresh_token"})
            self._access, self._expires = tok["access_token"], time.time() + int(tok.get("expires_in", 3600))
        return self._access

    def _get(self, url: str, params: dict, raw: bool = False):
        req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params),
                                     headers={"Authorization": f"Bearer {self._token()}"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                body = r.read(MAX_EXPORT_BYTES + 1)
        except urllib.error.HTTPError as e:
            raise DriveError(f"Drive refused ({e.code}): {e.read().decode(errors='replace')[:300]}") from e
        return body[:MAX_EXPORT_BYTES].decode("utf-8", errors="replace") if raw else json.loads(body)

    def files(self, q: str, modified_after: Optional[str] = None) -> Iterator[dict]:
        """Files matching the Drive query `q` (and modified after an RFC 3339
        time), newest first, across My Drive and shared drives."""
        if modified_after:
            q = f"({q}) and modifiedTime > '{modified_after}'"
        params = {"q": f"({q}) and trashed = false", "orderBy": "modifiedTime desc", "pageSize": 100,
                  "fields": "nextPageToken, files(id, name, mimeType, createdTime, modifiedTime, webViewLink)",
                  "includeItemsFromAllDrives": "true", "supportsAllDrives": "true", "corpora": "allDrives"}
        while True:
            page = self._get(FILES_URL, params)
            yield from page.get("files", [])
            if not page.get("nextPageToken"):
                return
            params["pageToken"] = page["nextPageToken"]

    def text(self, f: dict) -> str:
        """A file's text: Google Docs exported as plain text, text files read as is."""
        if f["mimeType"] == "application/vnd.google-apps.document":
            return self._get(f"{FILES_URL}/{f['id']}/export", {"mimeType": "text/plain"}, raw=True)
        return self._get(f"{FILES_URL}/{f['id']}", {"alt": "media", "supportsAllDrives": "true"}, raw=True)
