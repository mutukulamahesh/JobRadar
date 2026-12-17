"""Read-only mailbox connectors for the Email Discovery Agent: Gmail (REST) and Outlook (Microsoft Graph).

Least privilege, by construction:
  * Gmail scope:   https://www.googleapis.com/auth/gmail.readonly  (cannot send, modify, delete or label)
  * Outlook scope: Mail.Read (+ offline_access for the refresh token)  (cannot send or modify)
  * This module only ever issues GET requests to the mail APIs. The only POSTs go to the OAuth token
    endpoints (sign-in and token refresh). There is no send/reply/modify code path at all.
Tokens are stored per provider in data/secrets/ (git-ignored), never in the database or logs, and never
put in URLs. Client ids come from environment variables (.env).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets as pysecrets
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from radar.config import DATA_DIR, Secrets
from radar.runtime import tool

SECRETS_DIR = DATA_DIR / "secrets"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GRAPH_SCOPE = "https://graph.microsoft.com/Mail.Read offline_access"
GRAPH_API = "https://graph.microsoft.com/v1.0/me"
PROVIDERS = ("gmail", "outlook")
DEFAULT_GMAIL_QUERY = ('(from:(jobalerts-noreply@linkedin.com OR jobs-noreply@linkedin.com OR dice.com OR indeed.com OR '
                       'indeedmail.com OR ziprecruiter.com OR googlegroups.com) OR subject:(c2c OR "corp to corp" OR '
                       'requirement OR contract OR "job alert" OR hiring OR position OR role)) -in:chats')


class MailAuthError(Exception):
    """Credentials missing, revoked or insufficient: the user must (re)authorize. Not retried."""


# ---------------------------------------------------------------- token storage


def token_path(provider: str) -> Path:
    return SECRETS_DIR / f"{provider}_token.json"


def load_token(provider: str) -> dict | None:
    p = token_path(provider)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def save_token(provider: str, tok: dict) -> None:
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    p = token_path(provider)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(tok), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)  # best effort (no-op semantics on Windows)
    except OSError:
        pass
    tmp.replace(p)


def _client(provider: str) -> dict:
    s = Secrets()  # read fresh: credentials added to .env are picked up without restarting the worker
    if provider == "gmail":
        return {"client_id": s.gmail_client_id, "client_secret": s.gmail_client_secret}
    return {"client_id": s.outlook_client_id, "tenant": s.outlook_tenant or "common"}


def _token_url(provider: str) -> str:
    return GOOGLE_TOKEN if provider == "gmail" else f"https://login.microsoftonline.com/{_client('outlook')['tenant']}/oauth2/v2.0/token"


@tool("mail.status", category="mail", description="Is a mailbox connector configured and authorized? (no network)", log_calls=False)
def mail_status(ctx, provider: str) -> dict:
    c = _client(provider)
    if not c["client_id"]:
        env = "GMAIL_CLIENT_ID" if provider == "gmail" else "OUTLOOK_CLIENT_ID"
        return {"provider": provider, "state": "awaiting_credentials",
                "detail": f"awaiting OAuth client credentials ({env} in .env; see docs/EMAIL_SETUP.md)"}
    tok = load_token(provider)
    if not tok or not tok.get("refresh_token"):
        return {"provider": provider, "state": "awaiting_authorization",
                "detail": f"client configured; run: python -m radar.cli email-auth {provider}"}
    if tok.get("revoked"):
        return {"provider": provider, "state": "reauthorization_required", "detail": tok.get("revoked")}
    return {"provider": provider, "state": "ready", "detail": f"authorized {tok.get('authorized_at', '')}".strip(),
            "scope": tok.get("scope")}


def access_token(ctx, provider: str) -> str:
    tok = load_token(provider)
    if not tok or not tok.get("refresh_token"):
        raise MailAuthError(f"{provider}: not authorized")
    if tok.get("access_token") and tok.get("expires_at", 0) > time.time() + 60:
        return tok["access_token"]
    c = _client(provider)
    data = {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": c["client_id"]}
    if provider == "gmail":
        data["client_secret"] = c["client_secret"]
    else:
        data["scope"] = GRAPH_SCOPE
    resp = ctx.http.client.post(_token_url(provider), data=data, timeout=20)
    if resp.status_code in (400, 401):
        # invalid_grant: revoked / expired refresh token. Record it (without the response body) and stop.
        tok["revoked"] = f"refresh failed (HTTP {resp.status_code}); run: python -m radar.cli email-auth {provider}"
        save_token(provider, tok)
        raise MailAuthError(tok["revoked"])
    resp.raise_for_status()
    new = resp.json()
    tok["access_token"] = new["access_token"]
    tok["expires_at"] = time.time() + int(new.get("expires_in", 3600))
    if new.get("refresh_token"):  # Microsoft rotates refresh tokens
        tok["refresh_token"] = new["refresh_token"]
    save_token(provider, tok)
    return tok["access_token"]


def _get(ctx, provider: str, url: str, **kw) -> dict:
    headers = {"Authorization": f"Bearer {access_token(ctx, provider)}", **kw.pop("headers", {})}
    from radar.tools.http import HttpError

    try:
        return ctx.http.request("GET", url, headers=headers, **kw).json()
    except HttpError as exc:
        if exc.status in (401, 403):
            raise MailAuthError(f"{provider}: access denied (HTTP {exc.status}); re-authorize") from None
        raise


# ---------------------------------------------------------------- Gmail


def _b64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _gmail_bodies(payload: dict) -> tuple[str, str]:
    text, html = [], []

    def walk(part):
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and mime == "text/plain":
            text.append(_b64(data).decode("utf-8", errors="replace"))
        elif data and mime == "text/html":
            html.append(_b64(data).decode("utf-8", errors="replace"))
        for p in part.get("parts") or []:
            walk(p)

    walk(payload)
    return "\n".join(text), "\n".join(html)


def gmail_query(cfg: dict, since: datetime) -> str:
    g = cfg["sources"].get("gmail", {})
    labels = g.get("labels") or []
    label_q = ("(" + " OR ".join(f'label:"{lb}"' for lb in labels) + ") ") if labels else ""
    return f"{label_q}{g.get('query') or DEFAULT_GMAIL_QUERY} after:{int(since.replace(tzinfo=timezone.utc).timestamp())}"


def gmail_fetch(ctx, since: datetime, processed: set[str], limit: int) -> list[dict]:
    q = gmail_query(ctx.cfg, since)
    ids, page = [], None
    while len(ids) < limit:
        params = {"q": q, "maxResults": min(100, limit)}
        if page:
            params["pageToken"] = page
        data = _get(ctx, "gmail", f"{GMAIL_API}/messages?{urlencode(params)}")
        ids += [m["id"] for m in data.get("messages") or [] if m["id"] not in processed]
        page = data.get("nextPageToken")
        if not page:
            break
    out = []
    for mid in ids[:limit]:
        m = _get(ctx, "gmail", f"{GMAIL_API}/messages/{quote(mid)}?format=full")
        headers = {h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers") or []}
        text, html = _gmail_bodies(m.get("payload") or {})
        try:
            date = parsedate_to_datetime(headers["date"]).astimezone(timezone.utc).replace(tzinfo=None) if headers.get("date") else None
        except (TypeError, ValueError):
            date = None
        if date is None and m.get("internalDate"):
            date = datetime.fromtimestamp(int(m["internalDate"]) / 1000, tz=timezone.utc).replace(tzinfo=None)
        out.append({"id": mid, "ref": f"gmail:{mid}", "subject": headers.get("subject", ""), "sender": headers.get("from"),
                    "date": date, "text": text, "html": html, "web_url": f"https://mail.google.com/mail/u/0/#all/{mid}"})
    return out


# ---------------------------------------------------------------- Outlook (Microsoft Graph)

WELL_KNOWN_FOLDERS = {"inbox", "junkemail", "archive", "sentitems", "deleteditems", "drafts"}


def _graph_folder_id(ctx, name: str) -> str:
    if name.lower() in WELL_KNOWN_FOLDERS:
        return name.lower()
    data = _get(ctx, "outlook", f"{GRAPH_API}/mailFolders?{urlencode({'$filter': f'displayName eq {chr(39)}{name}{chr(39)}', '$top': 5})}")
    vals = data.get("value") or []
    if not vals:
        raise ValueError(f"outlook folder not found: {name}")
    return vals[0]["id"]


def outlook_fetch(ctx, since: datetime, processed: set[str], limit: int) -> list[dict]:
    o = ctx.cfg["sources"].get("outlook", {})
    out = []
    iso = since.replace(microsecond=0).isoformat() + "Z"
    for folder in o.get("folders") or ["inbox"]:
        fid = _graph_folder_id(ctx, folder)
        url = (f"{GRAPH_API}/mailFolders/{quote(fid)}/messages?" + urlencode({
            "$filter": f"receivedDateTime ge {iso}", "$orderby": "receivedDateTime asc", "$top": 50,
            "$select": "id,internetMessageId,subject,from,receivedDateTime,body,webLink"}))
        while url and len(out) < limit:
            data = _get(ctx, "outlook", url)
            for m in data.get("value") or []:
                if m["id"] in processed:
                    continue
                body = m.get("body") or {}
                is_html = (body.get("contentType") or "").lower() == "html"
                frm = (m.get("from") or {}).get("emailAddress") or {}
                sender = f"{frm.get('name', '')} <{frm.get('address', '')}>".strip() if frm else None
                try:
                    date = datetime.fromisoformat(m["receivedDateTime"].replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
                except (KeyError, ValueError):
                    date = None
                out.append({"id": m["id"], "ref": f"outlook:{m.get('internetMessageId') or m['id']}", "subject": m.get("subject") or "",
                            "sender": sender, "date": date, "text": "" if is_html else body.get("content", ""),
                            "html": body.get("content", "") if is_html else "", "web_url": m.get("webLink")})
                if len(out) >= limit:
                    break
            url = data.get("@odata.nextLink")
    return out


@tool("mail.fetch_new", category="mail", description="Fetch new messages from a read-only mailbox connector", log_calls=True)
def mail_fetch_new(ctx, provider: str, since_iso: str, processed_ids: list[str], limit: int = 200) -> list[dict]:
    """Messages received since `since_iso` that are not in processed_ids. Content stays in memory: the agent
    keeps only jobs from relevant emails plus message ids for incremental sync."""
    since = datetime.fromisoformat(since_iso)
    fn = gmail_fetch if provider == "gmail" else outlook_fetch
    return fn(ctx, since, set(processed_ids), int(limit))


# ---------------------------------------------------------------- interactive authorization (CLI only)


def _pkce() -> tuple[str, str]:
    verifier = pysecrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def authorize_gmail(open_browser=None, timeout_s: int = 300) -> dict:
    """Installed-app loopback flow with PKCE: opens Google's consent screen, receives the code on
    http://127.0.0.1:<random port>, exchanges it for tokens. Scope: gmail.readonly only."""
    import http.server
    import threading
    import webbrowser
    from urllib.parse import parse_qs, urlsplit

    import httpx

    c = _client("gmail")
    if not c["client_id"]:
        raise MailAuthError("GMAIL_CLIENT_ID is not set (see docs/EMAIL_SETUP.md)")
    verifier, challenge = _pkce()
    state = pysecrets.token_urlsafe(24)
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            qs = parse_qs(urlsplit(self.path).query)
            if qs.get("state", [""])[0] == state:
                result["code"] = qs.get("code", [None])[0]
                result["error"] = qs.get("error", [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Opportunity Radar: authorization received. You can close this tab.")

        def log_message(self, *a):  # keep the code out of console logs
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{srv.server_port}"
    url = GOOGLE_AUTH + "?" + urlencode({"client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code",
                                         "scope": GMAIL_SCOPE, "access_type": "offline", "prompt": "consent", "state": state,
                                         "code_challenge": challenge, "code_challenge_method": "S256"})
    t = threading.Thread(target=srv.handle_request, daemon=True)
    t.start()
    print("Opening Google sign-in. If no browser opens, visit:\n" + url)
    (open_browser or webbrowser.open)(url)
    t.join(timeout_s)
    srv.server_close()
    if not result.get("code"):
        raise MailAuthError(f"authorization not completed ({result.get('error') or 'timeout'})")
    resp = httpx.post(GOOGLE_TOKEN, data={"grant_type": "authorization_code", "code": result["code"], "redirect_uri": redirect,
                                          "client_id": c["client_id"], "client_secret": c["client_secret"],
                                          "code_verifier": verifier}, timeout=30)
    resp.raise_for_status()
    tok = resp.json()
    granted = set((tok.get("scope") or "").split())
    if granted - {GMAIL_SCOPE}:
        raise MailAuthError(f"unexpected extra scopes granted: {sorted(granted - {GMAIL_SCOPE})}; refusing to store")
    save_token("gmail", {"refresh_token": tok.get("refresh_token"), "access_token": tok["access_token"],
                         "expires_at": time.time() + int(tok.get("expires_in", 3600)), "scope": tok.get("scope"),
                         "authorized_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    return {"provider": "gmail", "scope": tok.get("scope")}


def authorize_outlook(printer=print, timeout_s: int = 900) -> dict:
    """Device-code flow: prints a code to enter at microsoft.com/devicelogin. Delegated Mail.Read only."""
    import httpx

    c = _client("outlook")
    if not c["client_id"]:
        raise MailAuthError("OUTLOOK_CLIENT_ID is not set (see docs/EMAIL_SETUP.md)")
    base = f"https://login.microsoftonline.com/{c['tenant']}/oauth2/v2.0"
    dc = httpx.post(f"{base}/devicecode", data={"client_id": c["client_id"], "scope": GRAPH_SCOPE}, timeout=30)
    dc.raise_for_status()
    d = dc.json()
    printer(d.get("message") or f"Go to {d['verification_uri']} and enter {d['user_code']}")
    deadline, interval = time.time() + min(timeout_s, int(d.get("expires_in", 900))), int(d.get("interval", 5))
    while time.time() < deadline:
        time.sleep(interval)
        r = httpx.post(f"{base}/token", data={"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                              "client_id": c["client_id"], "device_code": d["device_code"]}, timeout=30)
        body = r.json()
        if r.status_code == 200:
            save_token("outlook", {"refresh_token": body.get("refresh_token"), "access_token": body["access_token"],
                                   "expires_at": time.time() + int(body.get("expires_in", 3600)), "scope": body.get("scope"),
                                   "authorized_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            return {"provider": "outlook", "scope": body.get("scope")}
        if body.get("error") == "slow_down":
            interval += 5
        elif body.get("error") != "authorization_pending":
            raise MailAuthError(f"authorization failed: {body.get('error')}")
    raise MailAuthError("authorization timed out")


def revoke_local(provider: str) -> bool:
    """Forget the stored token (also revoke access in your Google / Microsoft account settings)."""
    p = token_path(provider)
    if p.exists():
        p.unlink()
        return True
    return False
