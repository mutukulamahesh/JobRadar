"""Notification Agent: instant alerts (desktop/email) + daily digest, with dedup and quiet hours."""

from __future__ import annotations

import html
import os
import smtplib
import subprocess
from datetime import datetime, timedelta
from email.message import EmailMessage

from sqlalchemy import select

from radar.config import DATA_DIR, secrets
from radar.db import session_scope
from radar.models import Job, NotificationLog, utcnow
from radar.runtime import AgentContext, AgentResult, tool
from radar.tools.qa_relevance import feed_clause

NAME = "notification"
PURPOSE = "Deliver high-priority alerts and daily contract/full-time digests without duplicates"
ALLOWED_TOOLS = ["notify.*"]

TOAST_PS = r"""
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$t = $xml.GetElementsByTagName('text')
$null = $t.Item(0).AppendChild($xml.CreateTextNode($env:RADAR_TOAST_TITLE))
$null = $t.Item(1).AppendChild($xml.CreateTextNode($env:RADAR_TOAST_BODY))
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe').Show($toast)
"""


def in_quiet_hours(cfg: dict, now: datetime | None = None) -> bool:
    qh = cfg.get("notifications", {}).get("quiet_hours") or []
    if len(qh) != 2:
        return False
    now = now or datetime.now()
    start, end = (datetime.strptime(x, "%H:%M").time() for x in qh)
    t = now.time()
    return (start <= t or t < end) if start > end else (start <= t < end)


def _log(s, key: str, channel: str, status: str, payload: dict) -> bool:
    if s.scalars(select(NotificationLog).where(NotificationLog.dedup_key == key)).first():
        return False
    s.add(NotificationLog(dedup_key=key, channel=channel, status=status, payload=payload))
    return True


@tool("notify.desktop", category="notify", description="Show a Windows toast (text passed via env vars, never interpolated)")
def desktop(ctx, title: str, body: str) -> bool:
    if os.name != "nt":
        return False
    env = {**os.environ, "RADAR_TOAST_TITLE": title[:120], "RADAR_TOAST_BODY": body[:240]}
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TOAST_PS], env=env,
                       capture_output=True, timeout=20)
    return r.returncode == 0


@tool("notify.email", category="notify", description="Send an email via configured SMTP")
def send_email(ctx, subject: str, html_body: str) -> bool:
    sec = secrets()
    if not sec.smtp_configured:
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sec.radar_smtp_user, sec.radar_email_to
    msg.set_content("Open in an HTML-capable client.")
    msg.add_alternative(html_body, subtype="html")
    with smtplib.SMTP(sec.radar_smtp_host, sec.radar_smtp_port, timeout=30) as smtp:
        smtp.starttls()
        smtp.login(sec.radar_smtp_user, sec.radar_smtp_password)
        smtp.send_message(msg)
    return True


def _row(j: Job) -> str:
    comp = j.comp_text or ""
    link = html.escape(j.apply_url or j.source_url or "#")
    return (f"<tr><td>{j.score:.0f}</td><td><a href='{link}'>{html.escape(j.title)}</a></td><td>{html.escape(j.company_name)}</td>"
            f"<td>{html.escape(j.location or j.workplace)}</td><td>{html.escape(comp)}</td>"
            f"<td>{html.escape(j.arrangement if j.track == 'contract' else j.sponsorship_status)}</td>"
            f"<td>{(j.posted_at or j.first_seen_at):%m-%d %H:%M}</td></tr>")


def build_digest(cfg: dict) -> tuple[str, int]:
    since = utcnow() - timedelta(hours=int(cfg["search"].get("freshness_hours_preferred", 48)))
    parts, total = [], 0
    with session_scope() as s:
        for track, label in (("contract", "Contract / C2C"), ("fulltime", "Full-time")):
            jobs = list(s.scalars(select(Job).where(Job.track == track, Job.status == "open", Job.is_primary.is_(True),
                                                    Job.eligibility_blocker.is_(None), feed_clause(cfg), Job.score.is_not(None),
                                                    Job.first_seen_at >= since).order_by(Job.score.desc()).limit(25)))
            total += len(jobs)
            rows = "".join(_row(j) for j in jobs) or "<tr><td colspan=7>No new matches.</td></tr>"
            parts.append(f"<h2>{label} ({len(jobs)})</h2><table border=1 cellpadding=4 cellspacing=0>"
                         f"<tr><th>Score</th><th>Title</th><th>Company</th><th>Location</th><th>Comp</th><th>Arrangement / Sponsorship</th><th>Posted/seen (UTC)</th></tr>{rows}</table>")
    body = f"<html><body style='font-family:Segoe UI,Arial'><h1>Opportunity Radar digest - {datetime.now():%Y-%m-%d %H:%M}</h1>{''.join(parts)}</body></html>"
    return body, total


@tool("notify.process", category="notify", description="Send instant alerts and refresh/send the digest")
def process(ctx) -> dict:
    cfg = ctx.cfg
    ncfg = cfg.get("notifications", {})
    out = {"instant_candidates": 0, "desktop_sent": 0, "email_sent": 0, "digest_written": False, "quiet_hours": in_quiet_hours(cfg)}
    since = utcnow() - timedelta(hours=48)
    with session_scope() as s:
        cands = list(s.scalars(select(Job).where(
            Job.status == "open", Job.is_primary.is_(True), Job.eligibility_blocker.is_(None), feed_clause(ctx.cfg),
            Job.score >= ncfg.get("instant_threshold", 75), Job.first_seen_at >= since).order_by(Job.score.desc())))
        out["instant_candidates"] = len(cands)
        sent = 0
        for j in cands:
            if sent >= ncfg.get("max_alerts_per_run", 5):
                break
            key = f"instant:{j.dup_group or j.id}"
            if s.scalars(select(NotificationLog).where(NotificationLog.dedup_key == key)).first():
                continue
            if out["quiet_hours"]:
                continue  # retried after quiet hours (not logged yet)
            status = "written"
            if ncfg.get("desktop", True):
                try:
                    ok = ctx.call("notify.desktop", f"[{j.track}] {j.score:.0f} - {j.title}", f"{j.company_name} | {j.location or j.workplace} | {j.comp_text or ''}")
                    status = "sent" if ok else "failed"
                    out["desktop_sent"] += ok
                except Exception:  # noqa: BLE001
                    status = "failed"
            _log(s, key, "desktop", status, {"job_id": j.id, "score": j.score, "title": j.title})
            sent += 1
    body, n = build_digest(cfg)
    path = DATA_DIR / "digests" / f"digest_{datetime.now():%Y-%m-%d}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    out["digest_written"], out["digest_jobs"], out["digest_path"] = True, n, str(path)
    if ncfg.get("email") and datetime.now().strftime("%H:%M") >= ncfg.get("digest_time", "07:30"):
        key = f"digest:{datetime.now():%Y-%m-%d}"
        with session_scope() as s:
            if not s.scalars(select(NotificationLog).where(NotificationLog.dedup_key == key)).first():
                ok = ctx.call("notify.email", f"Opportunity Radar: {n} new matches", body)
                _log(s, key, "email", "sent" if ok else "skipped_unconfigured", {"jobs": n})
                out["email_sent"] += ok
    return out


def run(ctx: AgentContext, state: dict) -> AgentResult:
    r = ctx.call("notify.process")
    return AgentResult(agent=NAME, status="success",
                       summary=f"{r['desktop_sent']} desktop alerts, digest {r.get('digest_jobs', 0)} jobs"
                               + (" (quiet hours)" if r["quiet_hours"] else ""), metrics=r)
