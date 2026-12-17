"""Email Discovery Agent (R-01 / R-02) against simulated Gmail and Outlook mailboxes (respx; no network).

Covers: least-privilege behaviour (GET-only mail APIs, POST only to token endpoints), awaiting-credentials
status, relevance filtering (irrelevant mail never stored), multi-requirement and alert parsing, original
message references, incremental sync, token refresh and revoked-token handling.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import time

import httpx
import pytest
import respx

import radar.agents  # noqa: F401
import radar.tools  # noqa: F401
from radar.agents import email_discovery, supervisor
from radar.db import session_scope
from radar.models import Job, SourceState, ToolCall
from radar.runtime import AgentContext, run_agent
from radar.tools import mail
from radar.tools.email_parse import parse_message, relevance, split_requirements

# ---------------------------------------------------------------- sample emails (synthetic, no personal data)

BLAST = """Hi,
Please find below our current requirements. Reply with your updated resume if interested.

Requirement 1:
Job Title: Senior SDET
Client: Acme Bank
Location: Remote (US)
Rate: $70/hr on C2C
Duration: 12 months
Skills: Playwright, TypeScript, API testing

Requirement 2:
Job Title: QA Automation Architect
Location: Dallas, TX (Hybrid)
Rate: $80/hr C2C
Duration: 6+ months
Skills: Selenium, Java, CI/CD pipelines

Requirement 3:
Job Title: Performance Test Engineer
Location: Plano, TX
Rate: $65/hr W2 only
Duration: 9 months
Skills: JMeter, LoadRunner

Thanks & Regards,
Ravi Kumar
Technical Recruiter, StaffCo Inc
ravi@staffco.example.com
"""

DIGEST = """=============================================================================
Today's topic summary
=============================================================================

Group: c2c-jobs@googlegroups.com
  - Need Java Developer - Remote [1 Update]
  - Hiring SDET with Playwright - Dallas TX [1 Update]

=============================================================================
Topic: Need Java Developer - Remote
Url: https://groups.google.com/g/c2c-jobs/t/aaa
=============================================================================

---------- 1 of 1 ----------
From: Recruiter A <a@vendorone.example.com>
Date: Dec 15 10:00AM -0600

Role: Java Developer
Location: Remote
Rate: $60/hr C2C
Duration: 12 months
Must have Spring Boot and Kafka experience in banking projects.

=============================================================================
Topic: Hiring SDET with Playwright - Dallas TX
Url: https://groups.google.com/g/c2c-jobs/t/bbb
=============================================================================

---------- 1 of 1 ----------
From: Recruiter B <b@vendortwo.example.com>
Date: Dec 15 11:00AM -0600

Hi, we have an immediate need for an automation engineer.
Location: Dallas, TX
Rate: $65/hr on C2C
Duration: 6 months
Skills: Playwright, TypeScript, REST API testing.

You received this digest because you're subscribed to updates for this group.
"""

ALERT_HTML = """<html><body><table>
<tr><td><a href="https://www.linkedin.com/comm/jobs/view/111?trk=x">Senior QA Automation Engineer</a> Globex · Remote</td></tr>
<tr><td><a href="https://www.linkedin.com/comm/jobs/view/222?trk=y">SDET II</a> Initech · Austin, TX</td></tr>
<tr><td><a href="https://www.linkedin.com/help">Help</a></td></tr></table></body></html>"""

SINGLE = """Role: Lead SDET
Location: Remote (US)
Duration: 12+ months contract
Rate: $75/hr on C2C
Playwright, TypeScript, API testing.
Thanks,
Priya Sharma
priya@vendorco.example.com
"""


# ---------------------------------------------------------------- parsing units


def test_multi_requirement_blast_splits_into_postings():
    posts = parse_message(subject="Urgent requirements - C2C", sender="Ravi <ravi@staffco.example.com>", date=None,
                          text=BLAST, ref="gmail:x")
    assert [p["title"] for p in posts] == ["Senior SDET", "QA Automation Architect", "Performance Test Engineer"]
    assert posts[0]["company"] == "Acme Bank" and posts[1]["company"] == "Staffco"
    assert posts[1]["location"] == "Dallas, TX (Hybrid)"
    assert all("ravi@staffco.example.com" in p["description"] for p in posts)  # shared recruiter signature
    assert "Selenium" not in posts[0]["description"]  # no leakage between sections
    assert len({p["external_id"] for p in posts}) == 3 and all(p["message_ref"] == "gmail:x" for p in posts)


def test_google_groups_digest():
    posts = parse_message(subject="Digest for c2c-jobs@googlegroups.com - 2 updates in 2 topics",
                          sender="c2c-jobs@googlegroups.com", date=None, text=DIGEST, ref="gmail:g")
    assert [p["title"] for p in posts] == ["Java Developer", "SDET with Playwright"]
    assert posts[0]["company"] == "Vendorone" and posts[1]["company"] == "Vendortwo"
    assert "Recruiter B" in posts[1]["sender"]
    assert "Playwright" not in posts[0]["description"]  # topic summary boilerplate is dropped
    assert "subscribed" not in posts[1]["description"]


def test_alert_digest_one_posting_per_job_link():
    posts = parse_message(subject="Your job alert", sender="LinkedIn <jobalerts-noreply@linkedin.com>", date=None,
                          text="", html=ALERT_HTML, ref="gmail:a")
    assert sorted(p["title"] for p in posts) == ["SDET II", "Senior QA Automation Engineer"]


def test_single_requirement_is_one_posting():
    assert len(split_requirements(SINGLE)) == 0
    (p,) = parse_message(subject="Lead SDET - Remote", sender="priya@vendorco.example.com", date=None, text=SINGLE)
    assert p["title"] == "Lead SDET" and p["company"] == "Vendorco"


@pytest.mark.parametrize("subject,sender,text,expected", [
    ("Urgent requirements - C2C", "ravi@staffco.example.com", BLAST, True),
    ("Your job alert", "jobalerts-noreply@linkedin.com", "", True),  # html carries the job links
    ("Order confirmation #1234", "orders@shop.example.com", "Your order has shipped", False),
    ("Your application was viewed", "jobs-noreply@linkedin.com", "Acme viewed your application", False),
    ("Lunch on Friday?", "friend@example.com", "Shall we meet at noon?", False),
    ("Webinar: QA trends", "events@vendor.example.com", "Join our webinar on testing", False),
    ("Lead SDET - Remote", "priya@vendorco.example.com", SINGLE, True),
])
def test_relevance(subject, sender, text, expected):
    html = ALERT_HTML if "alert" in subject else ""
    assert relevance(subject, sender, text, html)[0] is expected


# ---------------------------------------------------------------- simulated mailboxes


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def gmail_msg(mid, subject, sender, text="", html=""):
    parts = []
    if text:
        parts.append({"mimeType": "text/plain", "body": {"data": _b64(text)}})
    if html:
        parts.append({"mimeType": "text/html", "body": {"data": _b64(html)}})
    return {"id": mid, "internalDate": str(int(time.time() * 1000)),
            "payload": {"mimeType": "multipart/alternative", "parts": parts,
                        "headers": [{"name": "Subject", "value": subject}, {"name": "From", "value": sender},
                                    {"name": "Date", "value": "Tue, 15 Dec 2026 10:00:00 +0000"}]}}


GMAIL_BOX = {
    "m1": gmail_msg("m1", "Urgent requirements - C2C", "Ravi <ravi@staffco.example.com>", text=BLAST),
    "m2": gmail_msg("m2", "Your job alert", "LinkedIn <jobalerts-noreply@linkedin.com>", html=ALERT_HTML),
    "m3": gmail_msg("m3", "Order confirmation #1234", "Shop <orders@shop.example.com>", text="Your order SECRET-ORDER-42 has shipped"),
    "m4": gmail_msg("m4", "Lead SDET - Remote", "Priya Sharma <priya@vendorco.example.com>", text=SINGLE),
}


@pytest.fixture
def gmail_ready(monkeypatch):
    monkeypatch.setenv("GMAIL_CLIENT_ID", "test-client.apps.googleusercontent.com")
    monkeypatch.setenv("GMAIL_CLIENT_SECRET", "test-secret")
    shutil.rmtree(mail.SECRETS_DIR, ignore_errors=True)
    mail.save_token("gmail", {"refresh_token": "REFRESH-TOKEN-VALUE", "access_token": "old", "expires_at": 0,
                              "scope": mail.GMAIL_SCOPE})
    yield
    shutil.rmtree(mail.SECRETS_DIR, ignore_errors=True)


def mock_gmail(router, box=GMAIL_BOX):
    router.post(mail.GOOGLE_TOKEN).mock(return_value=httpx.Response(200, json={"access_token": "ACCESS-TOKEN-VALUE", "expires_in": 3600}))
    router.get(url__regex=r"https://gmail\.googleapis\.com/gmail/v1/users/me/messages\?.*").mock(
        return_value=httpx.Response(200, json={"messages": [{"id": k} for k in box]}))

    def one(request):
        assert request.headers["Authorization"] == "Bearer ACCESS-TOKEN-VALUE"
        mid = re.search(r"/messages/([^?]+)", str(request.url)).group(1)
        return httpx.Response(200, json=box[mid])

    router.get(url__regex=r"https://gmail\.googleapis\.com/gmail/v1/users/me/messages/[^?]+\?format=full").mock(side_effect=one)


def run_email(forced=True):
    return run_agent(email_discovery.NAME, email_discovery.ALLOWED_TOOLS,
                     lambda c: email_discovery.run(c, {"forced_agents": [email_discovery.NAME] if forced else []}),
                     workflow_run_id=None, task="test")


def test_gmail_sync_end_to_end(gmail_ready):
    with respx.mock(assert_all_called=False) as router:
        mock_gmail(router)
        res = run_email()
        assert res.status == "success", res.errors
        g = res.metrics["gmail"]
        assert g["messages"] == 4 and g["relevant"] == 3 and g["irrelevant"] == 1 and g["postings"] == 6
        # least privilege: GETs to the Gmail API; the only POST is the token refresh
        methods = {(c.request.method, c.request.url.host) for c in router.calls}
        assert methods == {("POST", "oauth2.googleapis.com"), ("GET", "gmail.googleapis.com")}
        assert not any(re.search(r"/(send|modify|trash|delete|batchModify|drafts)", str(c.request.url)) for c in router.calls)

    with session_scope() as s:
        jobs = {j.title: j for j in s.query(Job).filter(Job.source == "email")}
        assert {"Senior SDET", "QA Automation Architect", "Performance Test Engineer", "SDET II",
                "Senior QA Automation Engineer", "Lead SDET"} <= set(jobs)
        assert jobs["Senior SDET"].message_ref == "gmail:m1" and jobs["SDET II"].message_ref == "gmail:m2"
        assert jobs["Senior SDET"].arrangement == "c2c" and jobs["Senior SDET"].rate_min == 70
        assert jobs["Performance Test Engineer"].arrangement != "c2c"  # "W2 only"
        assert jobs["Lead SDET"].contact_name == "Priya Sharma"
        # the irrelevant email left no trace: no job, and nothing of its content in the sync cursor
        assert not s.query(Job).filter(Job.description_text.like("%SECRET-ORDER%")).count()
        cursor = s.get(SourceState, "gmail").cursor
        assert set(cursor) == {"watermark", "processed"} and "SECRET" not in json.dumps(cursor)
        # tokens never reach telemetry
        for tc in s.query(ToolCall):
            assert "TOKEN-VALUE" not in json.dumps([tc.args_summary, tc.result_summary, tc.error], default=str)


def test_gmail_incremental_sync(gmail_ready):
    with respx.mock(assert_all_called=False) as router:
        mock_gmail(router)
        run_email()
        with session_scope() as s:
            n = s.query(Job).count()
        before = len(router.calls)
        res = run_email()
        assert res.metrics["gmail"]["messages"] == 0  # all ids already processed
        assert not any("format=full" in str(c.request.url) for c in list(router.calls)[before:])  # nothing re-downloaded
    with session_scope() as s:
        assert s.query(Job).count() == n


def test_labels_and_query_are_configurable(gmail_ready):
    from datetime import datetime

    cfg = {"sources": {"gmail": {"labels": ["Jobs", "Recruiters"], "query": "from:dice.com"}}}
    q = mail.gmail_query(cfg, datetime(2026, 12, 1))
    assert q.startswith('(label:"Jobs" OR label:"Recruiters") from:dice.com after:')


def test_awaiting_credentials_is_reported_not_run(monkeypatch):
    monkeypatch.setenv("GMAIL_CLIENT_ID", "")
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "")
    shutil.rmtree(mail.SECRETS_DIR, ignore_errors=True)
    ctx = AgentContext(agent="supervisor", allowed_tools=supervisor.ALLOWED_TOOLS)
    chosen, reasons = supervisor.plan(ctx, [])
    assert "email_discovery" not in chosen
    assert "awaiting OAuth client credentials" in reasons["email_discovery"]
    res = run_email()
    assert res.status == "skipped" and "awaiting OAuth client credentials" in res.summary


def test_client_without_token_asks_for_authorization(monkeypatch):
    monkeypatch.setenv("GMAIL_CLIENT_ID", "x")
    shutil.rmtree(mail.SECRETS_DIR, ignore_errors=True)
    st = mail.mail_status(None, "gmail")
    assert st["state"] == "awaiting_authorization" and "email-auth gmail" in st["detail"]


def test_revoked_refresh_token(gmail_ready):
    with respx.mock(assert_all_called=False) as router:
        router.post(mail.GOOGLE_TOKEN).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
        res = run_email()
    assert res.status == "failed" and "email-auth gmail" in res.errors[0]
    assert "REFRESH-TOKEN-VALUE" not in res.errors[0]
    assert mail.mail_status(None, "gmail")["state"] == "reauthorization_required"


# ---------------------------------------------------------------- Outlook


@pytest.fixture
def outlook_ready(monkeypatch):
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "00000000-0000-0000-0000-000000000000")
    monkeypatch.setenv("GMAIL_CLIENT_ID", "")
    shutil.rmtree(mail.SECRETS_DIR, ignore_errors=True)
    mail.save_token("outlook", {"refresh_token": "MS-REFRESH", "access_token": "ACCESS-TOKEN-VALUE",
                                "expires_at": time.time() + 3600, "scope": "Mail.Read"})
    yield
    shutil.rmtree(mail.SECRETS_DIR, ignore_errors=True)


def graph_msg(mid, subject, sender, body, html=False):
    return {"id": mid, "internetMessageId": f"<{mid}@mail.example.com>", "subject": subject,
            "from": {"emailAddress": {"name": sender.split("@")[0], "address": sender}},
            "receivedDateTime": "2026-12-15T10:00:00Z", "webLink": f"https://outlook.office.com/mail/{mid}",
            "body": {"contentType": "html" if html else "text", "content": body}}


def test_outlook_sync_with_paging(outlook_ready):
    page1 = {"value": [graph_msg("o1", "Urgent requirements - C2C", "ravi@staffco.example.com", BLAST)],
             "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?$skiptoken=abc"}
    page2 = {"value": [graph_msg("o2", "Your job alert", "jobalerts-noreply@linkedin.com", ALERT_HTML, html=True),
                       graph_msg("o3", "Lunch on Friday?", "friend@example.com", "Shall we meet?")]}
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r".*skiptoken=abc").mock(return_value=httpx.Response(200, json=page2))
        router.get(url__regex=r"https://graph\.microsoft\.com/v1\.0/me/mailFolders/inbox/messages\?(\$|%24)filter.*").mock(
            return_value=httpx.Response(200, json=page1))
        res = run_email()
        assert {c.request.method for c in router.calls} == {"GET"}, res  # access token still valid: no POST at all
    assert res.status == "success", res.errors
    o = res.metrics["outlook"]
    assert o["messages"] == 3 and o["relevant"] == 2 and o["postings"] == 5
    with session_scope() as s:
        j = s.query(Job).filter(Job.title == "QA Automation Architect").one()
        assert j.message_ref == "outlook:<o1@mail.example.com>" and j.source_url.endswith("/o1")


def test_custom_outlook_folder_lookup(outlook_ready):
    ctx = AgentContext(agent="t", allowed_tools=["mail.*"])
    with respx.mock() as router:
        router.get(url__regex=r".*/me/mailFolders\?.*displayName.*").mock(
            return_value=httpx.Response(200, json={"value": [{"id": "FOLDER-1", "displayName": "Jobs"}]}))
        assert mail._graph_folder_id(ctx, "Jobs") == "FOLDER-1"
    assert mail._graph_folder_id(ctx, "Inbox") == "inbox"
