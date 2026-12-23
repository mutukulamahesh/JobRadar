"""Phase 4: send one approved application email through Gmail, only when you press Send.

Safety model (every rule is checked again right before the Gmail call):
  * Separate authorization: a second token (data/secrets/gmail_send_token.json) with gmail.send + your email
    address only, created by `python -m radar.cli email-send-auth`. The reading connector stays read-only.
  * Off by default: `sending.enabled: false` and `sending.dry_run: true`. A dry run builds and validates the exact
    message (headers, thread, attachment) and records it, but never calls Gmail's send endpoint.
  * Never automatic: only send_application(..., confirmed_by_user=True) sends, and only the dashboard / CLI call it
    after you press Send on an approved draft. No agent has a send tool; Mode C (automatic) stays disabled.
  * Verified identity: the send token's account (Google userinfo) must be the mailbox the radar reads, and the From
    address must be that account or one of its verified send-as aliases.
  * Correct threading: the original message is re-read (metadata only) to confirm its Gmail thread, Message-ID and
    subject; the reply carries threadId, In-Reply-To and References, and "Re: <original subject>".
  * Attachment validation: only the approved draft's resume, an active PDF/DOCX whose SHA-256 still matches the
    upload, under the size limit. Clarification emails (C2C not stated) go without it unless you chose to attach.
  * Duplicates: an attempt is claimed in the database before the call (unique per application and kind), another
    vendor's application for the same requirement blocks it, and the daily limit counts sent, in-progress and
    uncertain attempts (previous and concurrent).
  * Uncertain results (timeout, 5xx, unreadable reply) are recorded as "uncertain" and never retried: you check
    Gmail ("Check Gmail" looks for the attempt's X-Radar-Attempt header in the thread) or resolve it yourself.
  * Emergency stop: Settings / Application Center button or the file data/STOP_SENDING; checked twice per send.
"""

from __future__ import annotations

import base64
import hashlib
import re
import uuid
from datetime import timedelta
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, make_msgid
from urllib.parse import quote, urlencode

from radar.config import DATA_DIR
from radar.tools import mail

PROVIDER = "gmail_send"
SEND_SCOPES = ("https://www.googleapis.com/auth/gmail.send", "openid", "email")
USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
SEND_URL = f"{mail.GMAIL_API}/messages/send"
STOP_FILE = DATA_DIR / "STOP_SENDING"
MARKER_HEADER = "X-Radar-Attempt"
ATTACHMENT_TYPES = {".pdf": ("application", "pdf"),
                    ".docx": ("application", "vnd.openxmlformats-officedocument.wordprocessingml.document")}
ACTIVE = ("claimed", "sent", "uncertain")
DEFAULTS = {"enabled": False, "dry_run": True, "emergency_stop": False, "daily_limit": 5, "from_address": "",
            "max_attachment_mb": 5}


class SendRefused(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def settings(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("sending") or {})}


def stop_reason(cfg: dict) -> str | None:
    if settings(cfg)["emergency_stop"]:
        return "emergency stop is on (Settings → Sending)"
    if STOP_FILE.exists():
        return f"emergency stop file present ({STOP_FILE.name})"
    return None


def set_emergency_stop(on: bool) -> None:
    from radar.config import save_override

    if on:
        STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
        STOP_FILE.write_text("Sending stopped. Delete this file or turn the stop off in Settings to allow sending.\n",
                             encoding="utf-8")
    elif STOP_FILE.exists():
        STOP_FILE.unlink()
    save_override({"sending": {"emergency_stop": bool(on)}})


# ---------------------------------------------------------------- authorization


def authorize(open_browser=None) -> dict:
    """Opens Google's consent screen for gmail.send + your address. Stores a separate token with the verified
    account address. Never changes the read-only token."""
    import httpx

    def identity(tok: dict) -> dict:
        r = httpx.get(USERINFO, headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=20)
        r.raise_for_status()
        info = r.json()
        if not info.get("email") or info.get("email_verified") is False:
            raise mail.MailAuthError("Google did not return a verified email address for this account")
        return {"email": info["email"].lower()}

    return mail.authorize_gmail(open_browser=open_browser, scopes=SEND_SCOPES, store_as=PROVIDER, on_token=identity)


def forget() -> bool:
    p = mail.token_path(PROVIDER)
    if p.exists():
        p.unlink()
        return True
    return False


def status(cfg: dict) -> dict:
    s = settings(cfg)
    tok = mail.load_token(PROVIDER) or {}
    if not mail._client(PROVIDER)["client_id"]:
        auth = "awaiting OAuth client credentials (GMAIL_CLIENT_ID in .env)"
    elif not tok.get("refresh_token"):
        auth = "not authorized (python -m radar.cli email-send-auth)"
    elif tok.get("revoked"):
        auth = tok["revoked"]
    elif SEND_SCOPES[0] not in (tok.get("scope") or "").split():
        auth = f"authorized as {tok.get('email') or '?'} WITHOUT gmail.send (run email-send-auth again)"
    else:
        auth = f"authorized as {tok.get('email') or '?'}"
    mode = ("off" if not s["enabled"] else "dry run" if s["dry_run"] else "live (each send needs your click)")
    return {"mode": mode, "authorization": auth, "authorized_email": tok.get("email"), "stop": stop_reason(cfg),
            "daily_limit": int(s["daily_limit"]), "used_24h": usage_24h()}


# ---------------------------------------------------------------- checks that read Gmail (GET only)


def verify_identity(ctx, cfg: dict) -> tuple[str | None, list[str]]:
    """-> (From address, problems)."""
    tok = mail.load_token(PROVIDER)
    if not tok or not tok.get("refresh_token"):
        return None, ["sending is not authorized: python -m radar.cli email-send-auth"]
    if tok.get("revoked"):
        return None, [tok["revoked"]]
    if SEND_SCOPES[0] not in (tok.get("scope") or "").split():
        return None, ["the send authorization does not include gmail.send: run email-send-auth again and tick "
                      "\"Send email on your behalf\""]
    problems = []
    recorded = (tok.get("email") or "").lower()
    try:
        live = (mail._get(ctx, PROVIDER, USERINFO).get("email") or "").lower()
    except mail.MailAuthError as e:
        return None, [f"send authorization: {e}"]
    if not live or live != recorded:
        problems.append(f"the send token's account ({live or '?'}) is not the one recorded at authorization")
    reading = mail.gmail_profile_email(ctx)
    if reading and live and reading != live:
        problems.append(f"the sending account ({live}) is not the mailbox the radar reads ({reading}): the reply would "
                        "not be in the original thread")
    want = (settings(cfg)["from_address"] or live or "").lower()
    if want and want != live:
        aliases = mail._get(ctx, "gmail", f"{mail.GMAIL_API}/settings/sendAs").get("sendAs") or []
        ok = [a for a in aliases if (a.get("sendAsEmail") or "").lower() == want
              and (a.get("isPrimary") or a.get("verificationStatus") == "accepted")]
        if not ok:
            problems.append(f"{want} is not a verified send-as address of {live}")
    return want or None, problems


def original_headers(ctx, message_id: str) -> dict:
    q = urlencode([("format", "metadata"), *[("metadataHeaders", h)
                                              for h in ("Message-ID", "Subject", "From", "Reply-To", "References")]])
    m = mail._get(ctx, "gmail", f"{mail.GMAIL_API}/messages/{quote(message_id)}?{q}")
    h = {x["name"].lower(): x["value"] for x in (m.get("payload") or {}).get("headers") or []}
    return {"thread_id": m.get("threadId"), "message_id": h.get("message-id"), "subject": h.get("subject") or "",
            "from": h.get("from") or "", "reply_to": h.get("reply-to") or "", "references": h.get("references") or ""}


def validate_thread(ctx, job, draft, app) -> tuple[dict, list[str]]:
    from radar.tools.compose import subject_for

    meta = job.mail_meta or {}
    ref = job.message_ref or ""
    if not ref.startswith("gmail:"):
        return {}, ["the requirement did not arrive in the connected Gmail mailbox: reply from the original mailbox yourself"]
    live = original_headers(ctx, ref.split(":", 1)[1])
    problems = []
    if not live["thread_id"] or live["thread_id"] != meta.get("thread_id"):
        problems.append("the original email's Gmail thread changed or is missing")
    if not live["message_id"] or live["message_id"] != meta.get("message_id"):
        problems.append("the original email's Message-ID does not match the stored one")
    expected = subject_for({"mail_meta": {"subject": live["subject"]}}, None)
    if (draft.subject or "") != expected:
        problems.append(f"the subject should be “{expected}” to stay in the thread")
    header_addrs = {a.lower() for _, a in getaddresses([live["from"], live["reply_to"]]) if a}
    to = (draft.recipient or "").lower()
    if to not in header_addrs and getattr(app, "recipient_source", None) != "confirmed":
        problems.append(f"{to or 'no recipient'} is not the original sender or Reply-To (confirm the recipient first)")
    refs = " ".join(x for x in (live["references"], live["message_id"]) if x).strip()
    return {"thread_id": live["thread_id"], "in_reply_to": live["message_id"], "references": refs}, problems


# ---------------------------------------------------------------- attachment and message


def attachment_for(draft, cfg: dict, session) -> tuple[dict | None, list[str]]:
    from radar.models import Resume

    if draft.attach_resume is False:
        return None, []
    r = session.get(Resume, draft.resume_id) if draft.resume_id else None
    if r is None or r.active is False:
        return None, ["the draft's resume is missing or deactivated"]
    if not r.file_path:
        return None, ["the resume's original file is not stored: re-upload it in Settings → Resumes"]
    p = DATA_DIR / r.file_path
    ext = p.suffix.lower()
    if ext not in ATTACHMENT_TYPES:
        return None, [f"resume type {ext or '?'} is not allowed (PDF or DOCX only)"]
    if not p.exists():
        return None, [f"resume file missing: {r.file_path}"]
    data = p.read_bytes()
    limit = float(settings(cfg)["max_attachment_mb"]) * 1024 * 1024
    if len(data) > limit:
        return None, [f"resume file is larger than {settings(cfg)['max_attachment_mb']} MB"]
    sha = hashlib.sha256(data).hexdigest()
    if sha != r.sha256:
        return None, ["the resume file changed since upload (SHA-256 mismatch): re-upload or re-select it"]
    name = re.sub(r"[^\w.\- ]", "_", r.filename or f"resume{ext}")[:120]
    if not name.lower().endswith(ext):
        name += ext
    return {"name": name, "data": data, "type": ATTACHMENT_TYPES[ext], "sha256": sha}, []


def build_message(*, from_addr: str, from_name: str, to: str, subject: str, body: str, in_reply_to: str | None,
                  references: str | None, marker: str, att: dict | None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_addr)) if from_name else from_addr
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=from_addr.split("@")[-1] if "@" in from_addr else None)
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
    msg[MARKER_HEADER] = marker
    msg.set_content(body)
    if att:
        msg.add_attachment(att["data"], maintype=att["type"][0], subtype=att["type"][1], filename=att["name"])
    return msg


def body_problems(draft, cfg: dict, job, resume) -> list[str]:
    """The final (possibly edited) text is checked again: length, banned phrases, links, attachment wording,
    C2C offered only when the posting confirms it."""
    from radar.tools.compose import check_body

    name = ((cfg.get("application") or {}).get("sender_name") or "").strip()
    c2c_ok = job.track == "contract" and (job.c2c_status in ("confirmed", "conditional") or job.arrangement == "c2c")
    res = {"skills": list(resume.skills or [])} if resume is not None else None
    checks = check_body(draft.body or "", [], res, cfg, name, attach=draft.attach_resume is not False, c2c_ok=c2c_ok)
    checks.pop("skills_in_resume", None)  # the skills were checked when the draft was composed
    return [f"{k}: {v['detail']}" for k, v in checks.items() if not v["ok"]]


# ---------------------------------------------------------------- attempts: claim, limits, duplicates


def usage_24h(session=None) -> int:
    from sqlalchemy import func, select

    from radar.db import session_scope
    from radar.models import SendAttempt, utcnow

    def count(s):
        return s.scalar(select(func.count()).select_from(SendAttempt).where(
            SendAttempt.dry_run.is_(False), SendAttempt.status.in_(ACTIVE),
            SendAttempt.created_at >= utcnow() - timedelta(hours=24))) or 0

    if session is not None:
        return count(session)
    with session_scope() as s:
        return count(s)


def _claim(app, draft, job, kind: str, dry: bool, cfg: dict, fields: dict) -> int:
    """Insert the attempt first (this takes SQLite's write lock), then check limits and duplicates with that row
    in place, so two concurrent sends cannot both pass. Raises SendRefused."""
    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from radar.db import session_scope
    from radar.models import SendAttempt

    marker = fields["marker"]
    key = f"dry:{marker}" if dry else f"app:{app.id}:{kind}"
    try:
        with session_scope() as s:
            a = SendAttempt(idempotency_key=key, application_id=app.id, draft_id=draft.id, job_id=job.id,
                            requirement_key=job.requirement_key, kind=kind, dry_run=dry,
                            status="dry_run" if dry else "claimed", **fields)
            s.add(a)
            s.flush()
            if not dry:
                problems = []
                used = usage_24h(s)
                if used > int(settings(cfg)["daily_limit"]):
                    problems.append(f"daily limit reached ({used - 1} sent or in progress in the last 24 h, "
                                    f"limit {settings(cfg)['daily_limit']})")
                if job.requirement_key:
                    other = s.scalars(select(SendAttempt).where(
                        SendAttempt.requirement_key == job.requirement_key, SendAttempt.application_id != app.id,
                        SendAttempt.dry_run.is_(False), SendAttempt.status.in_(ACTIVE))).first()
                    if other:
                        problems.append(f"this requirement was already sent through another vendor (attempt #{other.id})")
                if problems:
                    raise SendRefused(problems)
            return a.id
    except IntegrityError:
        raise SendRefused([f"the {kind} email for this application was already sent or is in progress"]) from None


def _finish(attempt_id: int, status: str, *, error: str | None = None, gmail_id: str | None = None,
            app_update: bool = False) -> None:
    from radar.db import session_scope
    from radar.models import Application, ApplicationEvent, SendAttempt, utcnow

    with session_scope() as s:
        a = s.get(SendAttempt, attempt_id)
        a.status, a.error, a.finished_at = status, error, utcnow()
        if gmail_id:
            a.gmail_message_id = gmail_id
        if status == "void":  # definitely not sent: free the key so a corrected send is possible
            a.idempotency_key = f"{a.idempotency_key}:void:{a.id}"
        if status == "sent" and app_update:
            app = s.get(Application, a.application_id)
            to = "applied" if a.kind == "application" else "recruiter_contacted"
            if app.status not in ("applied", "recruiter_responded", "screening", "interview", "offer"):
                s.add(ApplicationEvent(application_id=app.id, from_status=app.status, to_status=to,
                                       note=f"sent via Gmail ({a.kind}), attempt #{a.id}"))
                app.status = to
                if to == "applied":
                    app.applied_at = utcnow()
            app.attachment_sha256 = a.attachment_sha256 or app.attachment_sha256


# ---------------------------------------------------------------- send


def send_application(application_id: int, cfg: dict, *, ctx=None, dry_run: bool | None = None,
                     confirmed_by_user: bool = False, http=None) -> dict:
    """Validate, then (dry run) record or (live) send the approved draft. -> {status, attempt_id, problems, preview}.
    Raises SendRefused when a live send must not happen. `http` (an httpx.Client) is injectable for tests."""
    import httpx
    from sqlalchemy import select

    from radar.db import session_scope
    from radar.models import Application, Job, OutreachDraft, Resume
    from radar.runtime import AgentContext
    from radar.tools.applications import presend_check

    s_cfg = settings(cfg)
    dry = True if s_cfg["dry_run"] else bool(dry_run)
    problems: list[str] = []
    if not dry:
        if not s_cfg["enabled"]:
            problems.append("sending is off (Settings → Sending)")
        if not confirmed_by_user:
            problems.append("a live send needs your explicit confirmation")
        if (cfg.get("application") or {}).get("mode") == "manual":
            problems.append("mode A (manual) is selected: send it yourself")
        stop = stop_reason(cfg)
        if stop:
            problems.append(stop)
    ctx = ctx or AgentContext(agent="sending", allowed_tools=[], cfg=cfg)
    problems += presend_check(application_id, cfg)
    with session_scope() as s:
        app = s.get(Application, application_id)
        job = s.get(Job, app.job_id)
        draft = s.scalars(select(OutreachDraft).where(OutreachDraft.application_id == app.id)
                          .order_by(OutreachDraft.id.desc())).first()
        if draft is None or draft.status != "approved":
            raise SendRefused(problems or ["the latest draft is not approved"])
        resume = s.get(Resume, draft.resume_id) if draft.resume_id else None
        problems += body_problems(draft, cfg, job, resume)
        att, ap = attachment_for(draft, cfg, s)
        problems += ap
        s.expunge_all()
    kind = "application" if draft.attach_resume is not False else "clarification"
    from_addr, ip = verify_identity(ctx, cfg)
    problems += ip
    thread, tp = validate_thread(ctx, job, draft, app)
    problems += tp
    problems = list(dict.fromkeys(problems))
    marker = uuid.uuid4().hex
    name = ((cfg.get("application") or {}).get("sender_name") or "").strip()
    msg = build_message(from_addr=from_addr or "unverified@invalid", from_name=name, to=draft.recipient or "",
                        subject=draft.subject or "", body=draft.body or "", in_reply_to=thread.get("in_reply_to"),
                        references=thread.get("references"), marker=marker, att=att)
    preview = {"from": msg["From"], "to": msg["To"], "subject": msg["Subject"], "in_reply_to": msg["In-Reply-To"],
               "thread_id": thread.get("thread_id"), "attachment": att["name"] if att else None, "kind": kind}
    fields = {"marker": marker, "from_address": from_addr, "recipient": draft.recipient, "subject": draft.subject,
              "gmail_thread_id": thread.get("thread_id"), "in_reply_to": thread.get("in_reply_to"),
              "attachment_name": att["name"] if att else None, "attachment_sha256": att["sha256"] if att else None,
              "checks": {"problems": problems, "preview": preview}}
    if dry:
        aid = _claim(app, draft, job, kind, True, cfg, fields)
        return {"status": "dry_run", "attempt_id": aid, "problems": problems, "preview": preview,
                "would_send": not problems}
    if problems:
        raise SendRefused(problems)
    aid = _claim(app, draft, job, kind, False, cfg, fields)
    late = stop_reason(__import__("radar.config", fromlist=["load_config"]).load_config())
    if late:  # emergency stop pressed while we were checking: not sent
        _finish(aid, "void", error=late)
        raise SendRefused([late])
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    client = http or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))  # no retries for a send, ever
    try:
        resp = client.post(SEND_URL, json={"raw": raw, "threadId": thread["thread_id"]},
                           headers={"Authorization": f"Bearer {mail.access_token(ctx, PROVIDER)}"})
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:  # never reached Google: not sent
        _finish(aid, "void", error=f"connection failed: {type(e).__name__}")
        return {"status": "failed", "attempt_id": aid, "problems": [f"not sent: connection failed ({type(e).__name__})"],
                "preview": preview}
    except (httpx.HTTPError, OSError) as e:  # the request may have reached Google
        _finish(aid, "uncertain", error=f"{type(e).__name__}: result unknown")
        return {"status": "uncertain", "attempt_id": aid, "preview": preview,
                "problems": ["result unknown: check Gmail's Sent folder (or press Check Gmail); it is not retried"]}
    finally:
        if http is None:
            client.close()
    if 200 <= resp.status_code < 300:
        try:
            gid = (resp.json() or {}).get("id")
        except ValueError:
            gid = None
        if gid:
            _finish(aid, "sent", gmail_id=gid, app_update=True)
            return {"status": "sent", "attempt_id": aid, "gmail_message_id": gid, "problems": [], "preview": preview}
        _finish(aid, "uncertain", error=f"HTTP {resp.status_code} without a message id")
        return {"status": "uncertain", "attempt_id": aid, "preview": preview,
                "problems": ["Gmail answered without a message id: check Gmail; it is not retried"]}
    if resp.status_code >= 500:
        _finish(aid, "uncertain", error=f"HTTP {resp.status_code}")
        return {"status": "uncertain", "attempt_id": aid, "preview": preview,
                "problems": [f"Gmail error {resp.status_code}: the result is unknown, check Gmail; it is not retried"]}
    _finish(aid, "void", error=f"HTTP {resp.status_code} (rejected, not sent)")
    return {"status": "failed", "attempt_id": aid, "preview": preview,
            "problems": [f"Gmail rejected the message (HTTP {resp.status_code}); nothing was sent"]}


# ---------------------------------------------------------------- uncertain attempts


def reconcile(attempt_id: int, cfg: dict, ctx=None) -> str:
    """Look for the attempt's marker header in the Gmail thread (read-only). -> sent | uncertain"""
    from radar.db import session_scope
    from radar.models import SendAttempt
    from radar.runtime import AgentContext

    ctx = ctx or AgentContext(agent="sending", allowed_tools=[], cfg=cfg)
    with session_scope() as s:
        a = s.get(SendAttempt, attempt_id)
        if a.status not in ("uncertain", "claimed"):
            return a.status
        thread, marker = a.gmail_thread_id, a.marker
    q = urlencode([("format", "metadata"), ("metadataHeaders", MARKER_HEADER)])
    t = mail._get(ctx, "gmail", f"{mail.GMAIL_API}/threads/{quote(thread)}?{q}") if thread else {}
    for m in t.get("messages") or []:
        hs = {h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers") or []}
        if hs.get(MARKER_HEADER.lower()) == marker:
            _finish(attempt_id, "sent", gmail_id=m.get("id"), app_update=True)
            return "sent"
    return "uncertain"


def resolve(attempt_id: int, sent: bool, note: str = "") -> None:
    """Your decision after checking Gmail. Not sent -> the attempt is voided and a new send becomes possible."""
    from radar.db import session_scope
    from radar.models import SendAttempt

    _finish(attempt_id, "sent" if sent else "void", error=None if sent else "marked not sent by you", app_update=sent)
    with session_scope() as s:
        s.get(SendAttempt, attempt_id).resolved_note = (note or ("confirmed sent" if sent else "confirmed not sent"))[:300]
