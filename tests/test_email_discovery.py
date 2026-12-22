"""Email Discovery Agent (R-01 / R-02) against simulated Gmail and Outlook mailboxes (respx; no network).

Covers: least-privilege behaviour (GET-only mail APIs, POST only to token endpoints), awaiting-credentials
status, relevance filtering (irrelevant mail never stored), multi-requirement and alert parsing, original
message references, incremental sync, token refresh and revoked-token handling.
"""

from __future__ import annotations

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
from radar.agents.email_discovery import CHECKPOINT_EVERY as CHECKPOINT
from radar.config import save_override
from radar.db import session_scope
from radar.models import Job, SourceState, ToolCall
from radar.runtime import AgentContext, run_agent
from radar.tools import mail
from radar.tools.email_parse import parse_message, relevance, split_requirements
from tests.mailsim import FakeGmail, FakeGraph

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


@pytest.fixture
def mail_cfg():
    """Select labels/folders (D-18 requires an explicit selection) and disable per-host spacing for speed."""
    from radar.config import OVERRIDE_FILE

    before = OVERRIDE_FILE.read_text(encoding="utf-8") if OVERRIDE_FILE.exists() else None

    def apply(**sources):
        base = {"career_monitoring": {"min_seconds_between_requests_per_host": 0},
                "gmail": {"labels": ["Jobs"]}, "outlook": {"folders": ["inbox"]}}
        for k, v in sources.items():
            base[k] = {**base.get(k, {}), **v}
        save_override({"sources": base})

    apply()
    yield apply
    if before is None:
        OVERRIDE_FILE.unlink(missing_ok=True)
    else:
        OVERRIDE_FILE.write_text(before, encoding="utf-8")


@pytest.fixture
def gmail_ready(monkeypatch, mail_cfg):
    monkeypatch.setenv("GMAIL_CLIENT_ID", "test-client.apps.googleusercontent.com")
    monkeypatch.setenv("GMAIL_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "")
    shutil.rmtree(mail.SECRETS_DIR, ignore_errors=True)
    mail.save_token("gmail", {"refresh_token": "REFRESH-TOKEN-VALUE", "access_token": "old", "expires_at": 0,
                              "scope": mail.GMAIL_SCOPE})
    yield mail_cfg
    shutil.rmtree(mail.SECRETS_DIR, ignore_errors=True)


def sample_gmail() -> FakeGmail:
    g = FakeGmail()
    g.add(1, "Urgent requirements - C2C", "Ravi <ravi@staffco.example.com>", text=BLAST)
    g.add(2, "Your job alert", "LinkedIn <jobalerts-noreply@linkedin.com>", html=ALERT_HTML)
    g.add(3, "Order confirmation #1234", "Shop <orders@shop.example.com>", text="Your order SECRET-ORDER-42 has shipped")
    g.add(4, "Lead SDET - Remote", "Priya Sharma <priya@vendorco.example.com>", text=SINGLE)
    g.add(5, "Not in the Jobs label", "Ravi <ravi@staffco.example.com>", text=SINGLE.replace("Lead SDET", "Hidden SDET"),
          labels=("INBOX",))
    return g


def run_email(forced=True):
    return run_agent(email_discovery.NAME, email_discovery.ALLOWED_TOOLS,
                     lambda c: email_discovery.run(c, {"forced_agents": [email_discovery.NAME] if forced else []}),
                     workflow_run_id=None, task="test")


def test_gmail_sync_end_to_end(gmail_ready):
    g = sample_gmail()
    with respx.mock(assert_all_called=False) as router:
        g.mount(router)
        res = run_email()
        assert res.status == "success", res.errors
        m = res.metrics["gmail"]
        assert m["messages"] == 4 and m["relevant"] == 3 and m["irrelevant"] == 1 and m["postings"] == 6 and m["backlog"] == 0
        # least privilege: GETs to the Gmail API; the only POST is the token refresh
        methods = {(c.request.method, c.request.url.host) for c in router.calls}
        assert methods == {("POST", "oauth2.googleapis.com"), ("GET", "gmail.googleapis.com")}
        assert not any(re.search(r"/(send|modify|trash|delete|batchModify|drafts)", str(c.request.url)) for c in router.calls)
    with session_scope() as s:
        jobs = {j.title: j for j in s.query(Job).filter(Job.source == "email")}
        assert {"Senior SDET", "QA Automation Architect", "Performance Test Engineer", "SDET II",
                "Senior QA Automation Engineer", "Lead SDET"} <= set(jobs)
        assert "Hidden SDET" not in jobs  # only the selected label is read
        assert jobs["Senior SDET"].message_ref.startswith("gmail:") and jobs["Senior SDET"].arrangement == "c2c"
        assert jobs["Performance Test Engineer"].arrangement != "c2c"  # "W2 only"
        assert jobs["Lead SDET"].contact_name == "Priya Sharma"
        # provider time (internalDate, yesterday), not the sender's Date header (2035)
        assert jobs["Lead SDET"].posted_at.year < 2035 and jobs["Lead SDET"].posted_at_source == "email_received"
        # the irrelevant email left no trace; tokens and content never reach telemetry or the cursor
        assert not s.query(Job).filter(Job.description_text.like("%SECRET-ORDER%")).count()
        cursor = s.get(SourceState, "gmail").cursor
        assert cursor["backlog"] == 0 and cursor["watermark"] and "SECRET" not in json.dumps(cursor)
        for tc in s.query(ToolCall):
            blob = json.dumps([tc.args_summary, tc.result_summary, tc.error], default=str)
            assert "TOKEN-VALUE" not in blob and "SECRET-ORDER" not in blob and "Ravi" not in blob


def test_gmail_incremental_sync_reads_nothing_twice(gmail_ready):
    g = sample_gmail()
    with respx.mock(assert_all_called=False) as router:
        g.mount(router)
        run_email()
        n_gets = len(g.gets)
        res = run_email()
        assert res.metrics["gmail"]["messages"] == 0 and len(g.gets) == n_gets  # nothing re-downloaded
        from radar.models import utcnow

        g.add(9, "Lead SDET - Remote", "priya@vendorco.example.com", text=SINGLE.replace("Lead SDET", "Staff SDET"),
              received=utcnow())  # arrives after the first sync
        res = run_email()
        assert res.metrics["gmail"]["messages"] == 1  # only the new one


def _blast(n: int) -> str:
    return f"Role: SDET {n}\nLocation: Remote (US)\nDuration: 6 months contract\nRate: $70/hr on C2C\nPlaywright.\n"


def test_d13_backlog_500_messages_limit_200_interrupted_and_restarted(gmail_ready):
    """D-13: 500 messages, 200 per run, a crash mid-run and an application restart: every message is read
    exactly once, none is skipped, and the sync point only advances when the backlog is empty."""
    from radar import db

    g = FakeGmail()
    for n in range(500):
        if n % 10 == 0:
            g.add(n, f"Requirement {n}", "rec@vendor.example.com", text=_blast(n))
        else:
            g.add(n, "Lunch on Friday?", "friend@example.com", text="Shall we meet at noon?")
    with respx.mock(assert_all_called=False) as router:
        g.mount(router)
        r1 = run_email().metrics["gmail"]
        assert (r1["listed"], r1["messages"], r1["backlog"]) == (500, 200, 300)
        with session_scope() as s:
            cur = s.get(SourceState, "gmail").cursor
        assert cur["watermark"] is None and cur["floor"] and cur["backlog"] == 300  # not advanced past unread mail

        g.fail_on_get = len(g.gets) + 60  # crash after 59 more reads (2 checkpoints of 25 saved)
        r2 = run_email()
        assert r2.status == "failed" and "simulated crash" in r2.errors[0]
        with session_scope() as s:
            cur = s.get(SourceState, "gmail").cursor
        assert cur["backlog"] == 250 and cur["watermark"] is None  # checkpoint at 50 kept the progress
        g.fail_on_get = None

        db.reset_engine()  # application restart: everything comes from the database again
        g.add(900, "Requirement new", "rec@vendor.example.com", text=_blast(900))  # new mail meanwhile
        r3 = run_email().metrics["gmail"]
        assert r3["messages"] == 200 and r3["backlog"] == 51
        r4 = run_email().metrics["gmail"]
        assert r4["messages"] == 51 and r4["backlog"] == 0
        with session_scope() as s:
            cur = s.get(SourceState, "gmail").cursor
        assert cur["watermark"] and cur["floor"] is None and cur["backlog"] == 0
        r5 = run_email().metrics["gmail"]
        assert r5["messages"] == 0
    # every message read; the ones read before the crash checkpoint were not lost; at most the 9 reads after
    # the last checkpoint were repeated (idempotent upserts)
    assert set(g.gets) == set(g.msgs)
    assert len(g.gets) - len(set(g.gets)) <= CHECKPOINT
    with session_scope() as s:
        titles = {t for (t,) in s.query(Job.title).filter(Job.source == "email")}
    assert titles == {f"SDET {n}" for n in range(0, 500, 10)} | {"SDET 900"}


def test_d13_newest_first_so_fresh_jobs_are_not_delayed(gmail_ready, mail_cfg):
    mail_cfg(gmail={"max_messages_per_run": 10})
    g = FakeGmail()
    for n in range(30):
        g.add(n, f"Requirement {n}", "rec@vendor.example.com", text=_blast(n))
    with respx.mock(assert_all_called=False) as router:
        g.mount(router)
        run_email()
    newest = sorted(g.msgs, key=lambda m: g.msgs[m]["ms"], reverse=True)[:10]
    assert g.gets == newest


def test_selection_required_before_reading(gmail_ready, mail_cfg):
    mail_cfg(gmail={"labels": []})
    st = mail.mail_status(None, "gmail")
    assert st["state"] == "awaiting_selection" and "email-labels gmail" in st["detail"]
    res = run_email()
    assert res.status == "skipped" and "choose the Gmail labels" in res.summary
    mail_cfg(gmail={"search_all_mail": True})  # explicit opt-in to the query mode
    assert mail.mail_status(None, "gmail")["state"] == "ready"


def test_query_mode_is_opt_in(gmail_ready):
    from datetime import datetime

    q = mail.gmail_query({"sources": {"gmail": {"query": "from:dice.com"}}}, datetime(2026, 12, 1))
    assert q.startswith("from:dice.com after:")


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


# ---------------------------------------------------------------- D-14 / D-15


INDEED_TWO = """<html><body><table>
<tr><td><a href="https://www.indeed.com/rc/clk?jk=aaa111&from=jobalert&tk=1">QA Automation Engineer</a> Globex - Remote</td></tr>
<tr><td><a href="https://www.indeed.com/rc/clk?jk=bbb222&from=jobalert&tk=2">QA Automation Engineer</a> Globex - Remote</td></tr>
<tr><td><a href="https://www.indeed.com/rc/clk?jk=aaa111&from=jobalert&tk=3">Apply now</a></td></tr>
<tr><td><a href="https://www.indeed.com/unsubscribe?id=9">Unsubscribe</a></td></tr></table></body></html>"""

ONE_LINK = """<html><body><p>New job for you</p>
<a href="https://www.linkedin.com/comm/jobs/view/4455667788?trackingId=x&refId=y">Senior SDET</a> Initech · Austin, TX
<a href="https://www.linkedin.com/comm/jobs/view/4455667788?trackingId=z">View job</a></body></html>"""


def test_d14_two_indeed_jobs_in_one_email_are_two_records():
    posts = parse_message(subject="2 new jobs", sender="Indeed <alert@indeed.com>", date=None, text="", html=INDEED_TWO)
    assert len(posts) == 2
    assert {p["apply_url"] for p in posts} == {"https://www.indeed.com/viewjob?jk=aaa111", "https://www.indeed.com/viewjob?jk=bbb222"}
    assert len({p["external_id"] for p in posts}) == 2


def test_d14_single_link_alert_and_tracking_params_do_not_split():
    posts = parse_message(subject="Senior SDET at Initech", sender="LinkedIn <jobalerts-noreply@linkedin.com>",
                          date=None, text="", html=ONE_LINK)
    assert len(posts) == 1 and posts[0]["title"] == "Senior SDET"
    assert posts[0]["apply_url"] == "https://www.linkedin.com/jobs/view/4455667788"


def test_d14_end_to_end_two_indeed_jobs(gmail_ready):
    g = FakeGmail()
    g.add(1, "2 new QA jobs", "Indeed <alert@indeed.com>", html=INDEED_TWO)
    with respx.mock(assert_all_called=False) as router:
        g.mount(router)
        run_email()
    with session_scope() as s:
        jobs = s.query(Job).filter(Job.source == "email").all()
    assert len(jobs) == 2 and len({j.external_id for j in jobs}) == 2


HTML_REQ = """<html><body><div>Hi,</div><div>Role: Senior SDET</div><div>Location: Remote (US)</div>
<div>Duration: 12 months contract</div><div>Rate: $72/hr on C2C</div><p>Playwright, TypeScript.</p>
<p>Apply: <a href="https://jobs.lever.co/acme/1234-abcd">https://jobs.lever.co/acme/1234-abcd</a></p>
<p><a href="https://vendor.example.com/unsubscribe?u=1">Unsubscribe</a></p>
<p>Thanks,<br>Priya Sharma<br>priya@vendorco.example.com</p></body></html>"""

HTML_DIGEST = "<html><body>" + "".join(f"<div>{line}</div>" for line in DIGEST.splitlines()) + "</body></html>"


def test_d15_html_only_requirement_alert_and_groups_digest():
    assert relevance("Senior SDET - Remote", "priya@vendorco.example.com", "", HTML_REQ)[0]
    (p,) = parse_message(subject="Senior SDET - Remote", sender="priya@vendorco.example.com", date=None, text="", html=HTML_REQ)
    assert p["title"] == "Senior SDET" and "Rate: $72/hr" in p["description"]
    assert p["apply_url"] == "https://jobs.lever.co/acme/1234-abcd"  # never the unsubscribe link
    assert relevance("Your job alert", "LinkedIn <jobalerts-noreply@linkedin.com>", "", ALERT_HTML)[0]
    posts = parse_message(subject="Digest for c2c-jobs@googlegroups.com - 2 updates in 2 topics",
                          sender="c2c-jobs@googlegroups.com", date=None, text="", html=HTML_DIGEST)
    assert [p["title"] for p in posts] == ["Java Developer", "SDET with Playwright"]


def test_d15_text_stub_falls_back_to_html():
    stub = "View this email in your browser."
    assert relevance("Senior SDET - Remote", "priya@vendorco.example.com", stub, HTML_REQ)[0]


def test_d18_requirement_never_uses_unsubscribe_or_tracking_link():
    text = ("Role: SDET\nRate: $70/hr C2C\nDuration: 6 months contract\n"
            "Unsubscribe: https://vendor.example.com/unsubscribe?u=1\nhttps://click.vendor.example.com/track/abc\n")
    (p,) = parse_message(subject="SDET - C2C", sender="rec@vendor.example.com", date=None, text=text)
    assert p["apply_url"] is None


# ---------------------------------------------------------------- Outlook


@pytest.fixture
def outlook_ready(monkeypatch, mail_cfg):
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "00000000-0000-0000-0000-000000000000")
    monkeypatch.setenv("GMAIL_CLIENT_ID", "")
    shutil.rmtree(mail.SECRETS_DIR, ignore_errors=True)
    mail.save_token("outlook", {"refresh_token": "MS-REFRESH", "access_token": "ACCESS-TOKEN-VALUE",
                                "expires_at": time.time() + 3600, "scope": "Mail.Read"})
    yield mail_cfg
    shutil.rmtree(mail.SECRETS_DIR, ignore_errors=True)


def test_outlook_sync(outlook_ready):
    fg = FakeGraph()
    fg.add("o1", "Urgent requirements - C2C", "ravi@staffco.example.com", BLAST)
    fg.add("o2", "Your job alert", "jobalerts-noreply@linkedin.com", ALERT_HTML, html=True)
    fg.add("o3", "Lunch on Friday?", "friend@example.com", "Shall we meet?")
    with respx.mock(assert_all_called=False) as router:
        fg.mount(router)
        res = run_email()
        assert {c.request.method for c in router.calls} == {"GET"}  # access token still valid: no POST at all
    assert res.status == "success", res.errors
    o = res.metrics["outlook"]
    assert o["messages"] == 3 and o["relevant"] == 2 and o["postings"] == 5
    with session_scope() as s:
        j = s.query(Job).filter(Job.title == "QA Automation Architect").one()
        assert j.message_ref == "outlook:<o1@mail.example.com>" and j.source_url.endswith("/o1")


def test_d13_outlook_multiple_folders_backlog(outlook_ready):
    """Two folders, 120 messages, 50 per run: one newest-first backlog across folders; nothing skipped."""
    from datetime import datetime, timedelta

    outlook_ready(outlook={"folders": ["inbox", "Recruiters"], "max_messages_per_run": 50})
    fg = FakeGraph()
    from tests.mailsim import RECENT

    t0 = RECENT.replace(tzinfo=None) - timedelta(hours=3)
    for n in range(120):
        folder = "inbox" if n % 2 else "FOLDER-R"
        fg.add(f"m{n:03}", f"Requirement {n}", "rec@vendor.example.com", _blast(n), folder=folder,
               received=t0 + timedelta(minutes=n))
    with respx.mock(assert_all_called=False) as router:
        fg.mount(router)
        runs = [run_email().metrics["outlook"] for _ in range(4)]
    assert [(r["messages"], r["backlog"]) for r in runs] == [(50, 70), (50, 20), (20, 0), (0, 0)]
    assert sorted(fg.gets) == sorted(fg.msgs) and len(fg.gets) == 120
    assert fg.gets[:2] == ["m119", "m118"]  # newest first across both folders


def test_custom_outlook_folder_lookup(outlook_ready):
    ctx = AgentContext(agent="t", allowed_tools=["mail.*"])
    fg = FakeGraph({"Jobs": "FOLDER-1"})
    with respx.mock(assert_all_called=False) as router:
        fg.mount(router)
        assert mail._graph_folder_id(ctx, "Jobs") == "FOLDER-1"
    assert mail._graph_folder_id(ctx, "Inbox") == "inbox"
