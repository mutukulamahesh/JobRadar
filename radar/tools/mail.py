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
import re
import secrets as pysecrets
import time
from datetime import datetime, timezone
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
    if provider.startswith("gmail"):  # gmail (read-only) and gmail_send (Phase 4) use the same OAuth client
        return {"client_id": s.gmail_client_id, "client_secret": s.gmail_client_secret}
    return {"client_id": s.outlook_client_id, "tenant": s.outlook_tenant or "common"}


def _token_url(provider: str) -> str:
    return GOOGLE_TOKEN if provider.startswith("gmail") else f"https://login.microsoftonline.com/{_client('outlook')['tenant']}/oauth2/v2.0/token"


@tool("mail.status", category="mail", description="Is a mailbox connector configured and authorized? (no network)", log_calls=False)
def mail_status(ctx, provider: str) -> dict:
    c = _client(provider)
    cfg = ctx.cfg if ctx is not None else __import__("radar.config", fromlist=["load_config"]).load_config()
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
    if not selection(cfg, provider)["ok"]:
        what = "Gmail labels" if provider == "gmail" else "Outlook folders"
        return {"provider": provider, "state": "awaiting_selection",
                "detail": f"authorized; choose the {what} to read: python -m radar.cli email-labels {provider}"}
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
    if provider.startswith("gmail"):
        data["client_secret"] = c["client_secret"]
    else:
        data["scope"] = GRAPH_SCOPE
    resp = ctx.http.client.post(_token_url(provider), data=data, timeout=20)
    if resp.status_code in (400, 401):
        # invalid_grant: revoked / expired refresh token. Record it (without the response body) and stop.
        cmd = "email-send-auth" if provider == "gmail_send" else f"email-auth {provider}"
        tok["revoked"] = f"refresh failed (HTTP {resp.status_code}); run: python -m radar.cli {cmd}"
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


def selection(cfg: dict, provider: str) -> dict:
    """Which mail the connector may read (D-18). By default only explicitly selected Gmail labels / Outlook folders;
    searching the whole mailbox needs an explicit opt-in (gmail.search_all_mail: true)."""
    sc = (cfg.get("sources") or {}).get(provider, {}) or {}
    if provider == "gmail":
        labels = [str(x).strip() for x in sc.get("labels") or [] if str(x).strip()]
        return {"labels": labels, "all": bool(sc.get("search_all_mail")), "ok": bool(labels) or bool(sc.get("search_all_mail"))}
    folders = [str(x).strip() for x in sc.get("folders") or [] if str(x).strip()]
    return {"folders": folders, "ok": bool(folders)}


def gmail_query(cfg: dict, since: datetime) -> str:
    """Search query for whole-mailbox mode (opt-in). Label mode lists by label id and only adds the time bound."""
    g = cfg["sources"].get("gmail", {})
    return f"{g.get('query') or DEFAULT_GMAIL_QUERY} after:{int(since.replace(tzinfo=timezone.utc).timestamp())}"


def _gmail_label_ids(ctx, names: list[str]) -> dict[str, str]:
    data = _get(ctx, "gmail", f"{GMAIL_API}/labels")
    by_name = {lb["name"].lower(): lb["id"] for lb in data.get("labels") or []}
    missing = [n for n in names if n.lower() not in by_name]
    if missing:
        raise ValueError(f"gmail label(s) not found: {', '.join(missing)} (python -m radar.cli email-labels gmail)")
    return {n: by_name[n.lower()] for n in names}


def gmail_list_ids(ctx, since: datetime, max_ids: int) -> tuple[list[dict], bool]:
    """All message ids in scope received after `since`, newest first. -> (items, truncated)."""
    sel = selection(ctx.cfg, "gmail")
    after = int(since.replace(tzinfo=timezone.utc).timestamp())
    queries = ([{"labelIds": lid, "q": f"after:{after}" + (f" {ctx.cfg['sources']['gmail'].get('query')}"
                                                          if ctx.cfg["sources"]["gmail"].get("query") else "")}
                for lid in _gmail_label_ids(ctx, sel["labels"]).values()] if sel["labels"]
               else [{"q": gmail_query(ctx.cfg, since)}])
    seen: dict[str, dict] = {}
    truncated = False
    for base in queries:  # one listing per label: Gmail ANDs multiple labelIds, the user means OR
        page = None
        while True:
            params = {**base, "maxResults": 500}
            if page:
                params["pageToken"] = page
            data = _get(ctx, "gmail", f"{GMAIL_API}/messages?{urlencode(params)}")
            for m in data.get("messages") or []:
                seen.setdefault(m["id"], {"id": m["id"]})
            page = data.get("nextPageToken")
            if not page:
                break
            if len(seen) >= max_ids:
                truncated = True
                break
    # Gmail message ids grow with time: newest first
    items = sorted(seen.values(), key=lambda i: int(i["id"], 16) if re.fullmatch(r"[0-9a-f]+", i["id"]) else 0, reverse=True)
    return items[:max_ids], truncated or len(items) > max_ids


def _ms_to_dt(ms) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


META_HEADERS = ("From", "Reply-To", "List-Id", "List-Unsubscribe", "Precedence", "Message-ID", "Subject", "Auto-Submitted")


def mail_meta_from_headers(headers: dict, thread_id: str | None = None) -> dict:
    """Header facts needed to choose a safe recipient later (headers: lower-cased name -> value). No body text."""
    from email.utils import getaddresses, parseaddr

    name, addr = parseaddr(headers.get("from") or "")
    reply = [a for _, a in getaddresses([headers.get("reply-to") or ""]) if a]
    bulk = (headers.get("precedence") or "").lower() in ("bulk", "list", "junk")
    return {"from_email": addr.lower() or None, "from_name": name or None, "reply_to": reply[0].lower() if reply else None,
            "list_id": headers.get("list-id") or None, "bulk": bulk or bool(headers.get("list-unsubscribe")),
            "auto_submitted": (headers.get("auto-submitted") or "no").lower() != "no",
            "message_id": headers.get("message-id") or None, "thread_id": thread_id, "subject": headers.get("subject") or ""}


def gmail_get(ctx, mid: str) -> dict:
    m = _get(ctx, "gmail", f"{GMAIL_API}/messages/{quote(mid)}?format=full")
    headers = {h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers") or []}
    text, html = _gmail_bodies(m.get("payload") or {})
    # internalDate = when Gmail received the message (provider timestamp). The Date header is set by the
    # sender and can be anything, so it is never used for sync or freshness.
    return {"id": mid, "ref": f"gmail:{mid}", "subject": headers.get("subject", ""), "sender": headers.get("from"),
            "date": _ms_to_dt(m.get("internalDate")), "text": text, "html": html,
            "web_url": f"https://mail.google.com/mail/u/0/#all/{mid}",
            "meta": mail_meta_from_headers(headers, m.get("threadId"))}


def gmail_get_meta(ctx, mid: str) -> dict:
    """Headers only (format=metadata): used to backfill mail_meta for jobs imported before it existed."""
    q = urlencode([("format", "metadata"), *[("metadataHeaders", h) for h in META_HEADERS]])
    m = _get(ctx, "gmail", f"{GMAIL_API}/messages/{quote(mid)}?{q}")
    headers = {h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers") or []}
    return mail_meta_from_headers(headers, m.get("threadId"))


def gmail_profile_email(ctx) -> str | None:
    """The connected mailbox's own address (gmail.readonly allows users/me/profile)."""
    return (_get(ctx, "gmail", f"{GMAIL_API}/profile").get("emailAddress") or "").lower() or None


WELL_KNOWN_FOLDERS = {"inbox", "junkemail", "archive", "sentitems", "deleteditems", "drafts"}


def _graph_folder_id(ctx, name: str) -> str:
    if name.lower() in WELL_KNOWN_FOLDERS:
        return name.lower()
    data = _get(ctx, "outlook", f"{GRAPH_API}/mailFolders?{urlencode({'$filter': f'displayName eq {chr(39)}{name}{chr(39)}', '$top': 5})}")
    vals = data.get("value") or []
    if not vals:
        raise ValueError(f"outlook folder not found: {name} (python -m radar.cli email-labels outlook)")
    return vals[0]["id"]


def _graph_dt(v) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def outlook_list_ids(ctx, since: datetime, max_ids: int) -> tuple[list[dict], bool]:
    """Ids and received times across all selected folders, newest first (one backlog for all folders)."""
    iso = since.replace(microsecond=0).isoformat() + "Z"
    items, truncated = [], False
    for folder in selection(ctx.cfg, "outlook")["folders"]:
        fid = _graph_folder_id(ctx, folder)
        url = (f"{GRAPH_API}/mailFolders/{quote(fid)}/messages?" + urlencode({
            "$filter": f"receivedDateTime ge {iso}", "$orderby": "receivedDateTime desc", "$top": 100,
            "$select": "id,receivedDateTime"}))
        n = 0
        while url:
            data = _get(ctx, "outlook", url)
            for m in data.get("value") or []:
                items.append({"id": m["id"], "received_at": m.get("receivedDateTime"), "folder": folder})
                n += 1
            url = data.get("@odata.nextLink")
            if url and n >= max_ids:
                truncated = True
                break
    uniq = {i["id"]: i for i in items}.values()
    out = sorted(uniq, key=lambda i: i.get("received_at") or "", reverse=True)
    return out[:max_ids], truncated or len(out) > max_ids


def outlook_get(ctx, mid: str) -> dict:
    m = _get(ctx, "outlook", f"{GRAPH_API}/messages/{quote(mid)}?" + urlencode(
        {"$select": "id,internetMessageId,subject,from,replyTo,conversationId,receivedDateTime,body,webLink"}))
    body = m.get("body") or {}
    is_html = (body.get("contentType") or "").lower() == "html"
    frm = (m.get("from") or {}).get("emailAddress") or {}
    sender = f"{frm.get('name', '')} <{frm.get('address', '')}>".strip() if frm else None
    return {"id": m["id"], "ref": f"outlook:{m.get('internetMessageId') or m['id']}", "subject": m.get("subject") or "",
            "sender": sender, "date": _graph_dt(m.get("receivedDateTime")), "text": "" if is_html else body.get("content", ""),
            "html": body.get("content", "") if is_html else "", "web_url": m.get("webLink"),
            "meta": {"from_email": (frm.get("address") or "").lower() or None, "from_name": frm.get("name") or None,
                     "reply_to": next(((r.get("emailAddress") or {}).get("address", "").lower() for r in m.get("replyTo") or []), None),
                     "list_id": None, "bulk": False, "auto_submitted": False, "message_id": m.get("internetMessageId"),
                     "thread_id": m.get("conversationId"), "subject": m.get("subject") or ""}}


@tool("mail.list_ids", category="mail", description="List message ids in the selected labels/folders since a time (read-only)", log_calls=True)
def mail_list_ids(ctx, provider: str, since_iso: str, max_ids: int = 5000) -> dict:
    """-> {"items": [{"id", "received_at"?, "folder"?}], "truncated": bool}, newest first. Ids only: no content."""
    fn = gmail_list_ids if provider == "gmail" else outlook_list_ids
    items, truncated = fn(ctx, datetime.fromisoformat(since_iso), int(max_ids))
    return {"items": items, "truncated": truncated}


@tool("mail.get_meta", category="mail", description="Read one message's headers only (read-only)", log_calls=False)
def mail_get_meta(ctx, provider: str, message_id: str) -> dict:
    if provider != "gmail":
        raise ValueError("header backfill is implemented for Gmail only")
    return gmail_get_meta(ctx, message_id)


@tool("mail.profile_email", category="mail", description="The connected mailbox's own address (read-only)", log_calls=False)
def mail_profile_email(ctx, provider: str) -> str | None:
    return gmail_profile_email(ctx) if provider == "gmail" else None


@tool("mail.get_message", category="mail", description="Read one message (read-only)", log_calls=False)
def mail_get_message(ctx, provider: str, message_id: str) -> dict:
    """Content stays in memory; not logged (log_calls=False keeps subjects and bodies out of telemetry)."""
    return (gmail_get if provider == "gmail" else outlook_get)(ctx, message_id)


@tool("mail.list_labels", category="mail", description="List Gmail labels / Outlook folders (names only)", log_calls=False)
def mail_list_labels(ctx, provider: str) -> list[str]:
    if provider == "gmail":
        return sorted(lb["name"] for lb in _get(ctx, "gmail", f"{GMAIL_API}/labels").get("labels") or [])
    data = _get(ctx, "outlook", f"{GRAPH_API}/mailFolders?{urlencode({'$top': 100, '$select': 'displayName'})}")
    return sorted(f["displayName"] for f in data.get("value") or [])


# ---------------------------------------------------------------- interactive authorization (CLI only)


def _pkce() -> tuple[str, str]:
    verifier = pysecrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def authorize_gmail(open_browser=None, timeout_s: int = 300, scopes: tuple[str, ...] = (GMAIL_SCOPE,),
                    store_as: str = "gmail", on_token=None) -> dict:
    """Installed-app loopback flow with PKCE: opens Google's consent screen, receives the code on
    http://127.0.0.1:<random port>, exchanges it for tokens. Default scope: gmail.readonly only.
    Phase 4 calls it with the send scopes and store_as="gmail_send" (a separate token; this module still
    never sends). Extra granted scopes are refused; on_token(tok) may add fields (the verified identity)."""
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
                                         "scope": " ".join(scopes), "access_type": "offline", "prompt": "consent", "state": state,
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
    allowed = set(scopes) | ({"https://www.googleapis.com/auth/userinfo.email"} if "email" in scopes else set())
    if granted - allowed:
        raise MailAuthError(f"unexpected extra scopes granted: {sorted(granted - allowed)}; refusing to store")
    missing = sorted(s for s in scopes if s.startswith("https://www.googleapis.com/auth/gmail") and s not in granted)
    if missing:  # Google lets you untick a permission on the consent screen
        raise MailAuthError(f"Google did not grant {missing}: add it under Data access and tick every requested "
                            "permission on the consent screen, then authorize again; nothing was stored")
    rec = {"refresh_token": tok.get("refresh_token"), "access_token": tok["access_token"],
           "expires_at": time.time() + int(tok.get("expires_in", 3600)), "scope": tok.get("scope"),
           "authorized_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if on_token:
        rec.update(on_token(tok) or {})
    save_token(store_as, rec)
    return {"provider": store_as, "scope": tok.get("scope"), **({"email": rec["email"]} if rec.get("email") else {})}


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
