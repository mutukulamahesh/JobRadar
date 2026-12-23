"""Phase 4: Gmail sending, fully mocked (respx). No real Gmail call is possible here: every Google endpoint is
mocked, and a route that is not mocked fails the test.

Covers: off / dry-run by default, explicit confirmation, separate send token + verified identity, send-as
aliases, thread / Message-ID / subject validation, attachment validation, duplicate and other-vendor
prevention, daily limit incl. in-progress and uncertain attempts, uncertain results never retried,
reconciliation through the marker header, emergency stop (also pressed mid-send), clarification without resume.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import time
from email import message_from_bytes
from email.policy import default as email_policy

import httpx
import pytest
import respx

from radar.config import DATA_DIR, load_config
from radar.db import session_scope
from radar.models import Application, Job, OutreachDraft, Resume, SendAttempt
from radar.tools import gmail_send, mail

ME = "me@mail.example"
GAPI = mail.GMAIL_API
ORIG_ID = "<orig-1@agency.example>"


@pytest.fixture
def cfg():
    c = copy.deepcopy(load_config())
    c["application"]["sender_name"] = "Test Candidate"
    c["sending"] = {**gmail_send.DEFAULTS}
    c["http"] = {**(c.get("http") or {}), "min_interval_s": 0, "max_retries": 0}
    return c


@pytest.fixture
def live(cfg):
    cfg["sending"].update(enabled=True, dry_run=False)
    return cfg


@pytest.fixture(autouse=True)
def tokens():
    mail.SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    far = time.time() + 3600
    mail.save_token("gmail", {"refresh_token": "r", "access_token": "read-token", "expires_at": far})
    mail.save_token(gmail_send.PROVIDER, {"refresh_token": "r2", "access_token": "send-token", "expires_at": far,
                                          "email": ME, "scope": " ".join(gmail_send.SEND_SCOPES)})
    if gmail_send.STOP_FILE.exists():
        gmail_send.STOP_FILE.unlink()
    yield
    for p in ("gmail", gmail_send.PROVIDER):
        mail.token_path(p).unlink(missing_ok=True)
    gmail_send.STOP_FILE.unlink(missing_ok=True)


def resume_file(name="sdet_v1_resume.pdf", data=b"%PDF-1.4 test resume"):
    p = DATA_DIR / "resumes" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return f"resumes/{name}", hashlib.sha256(data).hexdigest()


def make_app(*, attach=True, c2c="confirmed", req="r1", msg="m1", thread="t1", sender="priya@agency.example",
             body=None, recipient_source=None) -> int:
    path, sha = resume_file()
    with session_scope() as s:
        r = s.query(Resume).filter_by(sha256=sha).first()
        if r is None:
            r = Resume(profile="sdet", filename="Candidate_SDET.pdf", sha256=sha, skills=["playwright", "java"], label="SDET",
                       role_families=["sdet"], seniority="senior", active=True, file_path=path)
            s.add(r)
            s.flush()
        j = Job(source="email", external_id=f"x{msg}", company_name="Agency", title="Senior SDET", content_hash="h", track="contract",
                arrangement="c2c" if c2c == "confirmed" else "contract_unspecified", c2c_status=c2c, qa_class="qa", resume_id=r.id,
                resume_recommendation="auto", skills=["playwright", "java"], score=80.0, is_primary=True, status="open",
                message_ref=f"gmail:{msg}", requirement_key=req,
                mail_meta={"from_email": sender, "from_name": "Priya Shah", "subject": "Senior SDET",
                           "thread_id": thread, "message_id": ORIG_ID})
        s.add(j)
        s.flush()
        a = Application(job_id=j.id, status="application_prepared", recipient_source=recipient_source,
                        recipient_email=sender if recipient_source else None)
        s.add(a)
        s.flush()
        text = body or ("Hi Priya,\n\nI'm interested in the Senior SDET position. I have experience in Playwright and Java.\n\n"
                        + ("I am interested in pursuing this opportunity on a C2C basis through my current employer.\n\n"
                           "Please find my resume attached. Let me know if we can connect to discuss the role.\n\n" if attach else
                           "Could you please confirm if C2C is an option for this position?\n\nOnce you confirm, I can send my resume.\n\n")
                        + "Thanks,\nTest Candidate\n")
        s.add(OutreachDraft(application_id=a.id, channel="email", body=text, status="approved", thread_id="th",
                            method="compose_v1", subject="Re: Senior SDET", recipient=sender, resume_id=r.id, checks={},
                            attach_resume=attach))
        return a.id


def mock_google(router, *, profile=ME, userinfo=ME, thread="t1", subject="Senior SDET", msg_id=ORIG_ID,
                aliases=None, send_status=200, send_json=None, send_exc=None):
    router.get(gmail_send.USERINFO).mock(return_value=httpx.Response(200, json={"email": userinfo, "email_verified": True}))
    router.get(f"{GAPI}/profile").mock(return_value=httpx.Response(200, json={"emailAddress": profile}))
    router.get(url__regex=rf"{GAPI}/messages/m\d\?.*").mock(return_value=httpx.Response(200, json={
        "id": "m1", "threadId": thread, "payload": {"headers": [
            {"name": "Message-ID", "value": msg_id}, {"name": "Subject", "value": subject},
            {"name": "From", "value": "Priya Shah <priya@agency.example>"}, {"name": "References", "value": "<older@agency.example>"}]}}))
    router.get(f"{GAPI}/settings/sendAs").mock(return_value=httpx.Response(200, json={"sendAs": aliases or [
        {"sendAsEmail": ME, "isPrimary": True}]}))
    route = router.post(gmail_send.SEND_URL)
    if send_exc:
        route.mock(side_effect=send_exc)
    else:
        route.mock(return_value=httpx.Response(send_status, json=send_json if send_json is not None else {"id": "sent-1", "threadId": thread}))
    return route


def sent_mime(route):
    raw = json.loads(route.calls.last.request.content)["raw"]
    return message_from_bytes(base64.urlsafe_b64decode(raw), policy=email_policy), json.loads(route.calls.last.request.content)


def attempts():
    with session_scope() as s:
        return [(a.status, a.kind, a.dry_run) for a in s.query(SendAttempt).order_by(SendAttempt.id)]


def app_status(app_id):
    with session_scope() as s:
        return s.get(Application, app_id).status


# ---------------------------------------------------------------- defaults


def test_defaults_are_off_and_dry_run():
    s = gmail_send.settings(load_config())
    assert s["enabled"] is False and s["dry_run"] is True and s["emergency_stop"] is False


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_dry_run_validates_and_never_posts(respx_mock, cfg):
    app_id = make_app()
    route = mock_google(respx_mock)
    out = gmail_send.send_application(app_id, cfg, confirmed_by_user=True)  # config dry_run wins
    assert out["status"] == "dry_run" and out["would_send"] and not out["problems"], out
    assert out["preview"]["in_reply_to"] == ORIG_ID and out["preview"]["thread_id"] == "t1"
    assert out["preview"]["attachment"] == "Candidate_SDET.pdf" and out["preview"]["subject"] == "Re: Senior SDET"
    assert route.call_count == 0 and attempts() == [("dry_run", "application", True)]
    assert app_status(app_id) == "application_prepared"


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_live_needs_enabled_and_your_confirmation(respx_mock, cfg, live):
    app_id = make_app()
    route = mock_google(respx_mock)
    off = copy.deepcopy(live)
    off["sending"]["enabled"] = False
    with pytest.raises(gmail_send.SendRefused, match="sending is off"):
        gmail_send.send_application(app_id, off, dry_run=False, confirmed_by_user=True)
    with pytest.raises(gmail_send.SendRefused, match="explicit confirmation"):
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=False)
    assert route.call_count == 0 and attempts() == []


# ---------------------------------------------------------------- a correct send


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_live_send_threads_attaches_and_records(respx_mock, live):
    app_id = make_app()
    route = mock_google(respx_mock)
    out = gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert out["status"] == "sent" and out["gmail_message_id"] == "sent-1" and route.call_count == 1
    msg, payload = sent_mime(route)
    assert payload["threadId"] == "t1"
    assert msg["To"] == "priya@agency.example" and msg["Subject"] == "Re: Senior SDET" and ME in msg["From"]
    assert msg["In-Reply-To"] == ORIG_ID and msg["References"] == f"<older@agency.example> {ORIG_ID}"
    assert msg[gmail_send.MARKER_HEADER]
    att = [p for p in msg.iter_attachments()]
    assert len(att) == 1 and att[0].get_filename() == "Candidate_SDET.pdf" and att[0].get_content_type() == "application/pdf"
    assert route.calls.last.request.headers["authorization"] == "Bearer send-token"  # the separate send token
    assert app_status(app_id) == "applied" and attempts() == [("sent", "application", False)]
    with pytest.raises(gmail_send.SendRefused, match="already (sent|applied)"):  # no duplicate, ever (pre-send check or attempt key)
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert route.call_count == 1


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_clarification_goes_without_resume_then_application_is_allowed(respx_mock, live):
    app_id = make_app(attach=False, c2c="unknown")
    route = mock_google(respx_mock)
    out = gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert out["status"] == "sent" and out["preview"]["kind"] == "clarification"
    msg, _ = sent_mime(route)
    assert list(msg.iter_attachments()) == [] and "C2C is an option" in msg.get_body().get_content()
    assert app_status(app_id) == "recruiter_contacted"
    # C2C confirmed later: a new approved draft with the resume is a different kind, so it may go
    with session_scope() as s:
        d = s.query(OutreachDraft).one()
        s.add(OutreachDraft(application_id=app_id, channel="email", status="approved", thread_id="th2", method="compose_v1",
                            subject=d.subject, recipient=d.recipient, resume_id=d.resume_id, checks={}, attach_resume=True,
                            body="Hi Priya,\n\nThanks for confirming. Please find my resume attached.\n\nThanks,\nTest Candidate\n"))
    out2 = gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert out2["status"] == "sent" and route.call_count == 2


# ---------------------------------------------------------------- uncertain and failed results


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_server_error_is_uncertain_and_never_retried(respx_mock, live):
    app_id = make_app()
    route = mock_google(respx_mock, send_status=503, send_json={})
    out = gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert out["status"] == "uncertain" and route.call_count == 1  # exactly one call
    assert app_status(app_id) == "application_prepared"
    with pytest.raises(gmail_send.SendRefused, match="already sent or is in progress"):
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert route.call_count == 1
    # Check Gmail: the thread holds a message with our marker -> sent
    with session_scope() as s:
        a = s.query(SendAttempt).one()
        aid, marker = a.id, a.marker
    respx_mock.get(url__regex=rf"{GAPI}/threads/t1\?.*").mock(return_value=httpx.Response(200, json={"messages": [
        {"id": "orig", "payload": {"headers": []}},
        {"id": "found-1", "payload": {"headers": [{"name": gmail_send.MARKER_HEADER, "value": marker}]}}]}))
    assert gmail_send.reconcile(aid, live) == "sent" and app_status(app_id) == "applied"


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_timeout_after_sending_is_uncertain(respx_mock, live):
    app_id = make_app()
    route = mock_google(respx_mock, send_exc=httpx.ReadTimeout("slow"))
    out = gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert out["status"] == "uncertain" and route.call_count == 1
    # you checked Gmail and it is not there: void it, then a new send is possible
    with session_scope() as s:
        aid = s.query(SendAttempt).one().id
    gmail_send.resolve(aid, sent=False)
    respx_mock.post(gmail_send.SEND_URL).mock(return_value=httpx.Response(200, json={"id": "sent-2"}))
    assert gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)["status"] == "sent"


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_rejected_or_unreachable_is_not_sent(respx_mock, live):
    app_id = make_app()
    route = mock_google(respx_mock, send_status=400, send_json={"error": {"message": "bad"}})
    assert gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)["status"] == "failed"
    route.mock(side_effect=httpx.ConnectError("offline"))
    assert gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)["status"] == "failed"
    assert [a[0] for a in attempts()] == ["void", "void"] and app_status(app_id) == "application_prepared"


# ---------------------------------------------------------------- identity, thread, attachment


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_sending_account_must_be_the_read_mailbox(respx_mock, live):
    app_id = make_app()
    route = mock_google(respx_mock, profile="other@mail.example")
    with pytest.raises(gmail_send.SendRefused, match="not the mailbox the radar reads"):
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert route.call_count == 0


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_send_as_alias_must_be_verified(respx_mock, live):
    app_id = make_app()
    live["sending"]["from_address"] = "alias@mail.example"
    route = mock_google(respx_mock, aliases=[{"sendAsEmail": ME, "isPrimary": True},
                                             {"sendAsEmail": "alias@mail.example", "verificationStatus": "pending"}])
    with pytest.raises(gmail_send.SendRefused, match="not a verified send-as"):
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    respx_mock.get(f"{GAPI}/settings/sendAs").mock(return_value=httpx.Response(200, json={"sendAs": [
        {"sendAsEmail": "alias@mail.example", "verificationStatus": "accepted"}]}))
    assert gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)["status"] == "sent"
    msg, _ = sent_mime(route)
    assert "alias@mail.example" in msg["From"]


@pytest.mark.parametrize("kw,needle", [({"thread": "t9"}, "thread changed"), ({"msg_id": "<other@x>"}, "Message-ID"),
                                       ({"subject": "Different subject"}, "subject should be")])
@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_thread_must_match_the_original(respx_mock, live, kw, needle):
    app_id = make_app()
    route = mock_google(respx_mock, **kw)
    with pytest.raises(gmail_send.SendRefused, match=needle):
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert route.call_count == 0


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_changed_resume_file_is_refused(respx_mock, live):
    app_id = make_app()
    route = mock_google(respx_mock)
    (DATA_DIR / "resumes" / "sdet_v1_resume.pdf").write_bytes(b"%PDF-1.4 tampered")
    with pytest.raises(gmail_send.SendRefused, match="changed since upload"):
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert route.call_count == 0


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_edited_text_is_checked_again(respx_mock, live):
    body = ("Hi Priya,\n\nI'm interested in the Senior SDET position. Visit https://my.site\n\n"
            "Thanks,\nTest Candidate\n")  # a link, and no word about the attached resume
    app_id = make_app(body=body)
    route = mock_google(respx_mock)
    with pytest.raises(gmail_send.SendRefused) as e:
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert any("no_links" in p for p in e.value.problems) and any("attachment_matches_text" in p for p in e.value.problems)
    assert route.call_count == 0


# ---------------------------------------------------------------- duplicates and limits


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_one_vendor_per_requirement(respx_mock, live):
    a1 = make_app(msg="m1", req="r7")
    a2 = make_app(msg="m2", req="r7", sender="ravi@vendor2.example", recipient_source="confirmed")
    route = mock_google(respx_mock)
    assert gmail_send.send_application(a1, live, dry_run=False, confirmed_by_user=True)["status"] == "sent"
    with pytest.raises(gmail_send.SendRefused):
        gmail_send.send_application(a2, live, dry_run=False, confirmed_by_user=True)
    assert route.call_count == 1


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_daily_limit_counts_uncertain_and_in_progress(respx_mock, live):
    live["sending"]["daily_limit"] = 1
    a1 = make_app(msg="m1", req="r1")
    a2 = make_app(msg="m2", req="r2")
    mock_google(respx_mock, send_status=502, send_json={})
    assert gmail_send.send_application(a1, live, dry_run=False, confirmed_by_user=True)["status"] == "uncertain"
    with pytest.raises(gmail_send.SendRefused, match="daily limit"):
        gmail_send.send_application(a2, live, dry_run=False, confirmed_by_user=True)


# ---------------------------------------------------------------- emergency stop


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_emergency_stop(respx_mock, live, monkeypatch):
    app_id = make_app()
    route = mock_google(respx_mock)
    gmail_send.STOP_FILE.write_text("stop", encoding="utf-8")
    with pytest.raises(gmail_send.SendRefused, match="emergency stop"):
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    gmail_send.STOP_FILE.unlink()
    # pressed while the checks were running: the second check stops it before the Gmail call
    calls = {"n": 0}
    real = gmail_send.stop_reason

    def late_stop(c):
        calls["n"] += 1
        return "emergency stop is on" if calls["n"] >= 2 else real(c)

    monkeypatch.setattr(gmail_send, "stop_reason", late_stop)
    with pytest.raises(gmail_send.SendRefused, match="emergency stop"):
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert route.call_count == 0 and attempts()[-1][0] == "void"


def test_no_agent_can_send():
    from radar.agents import AGENT_MODULES

    for name, mod in AGENT_MODULES.items():
        assert not any("send" in t and not t.startswith("notify") for t in mod.ALLOWED_TOOLS), (name, mod.ALLOWED_TOOLS)
    src = (mail.__file__ and open(mail.__file__, encoding="utf-8").read())
    assert "messages/send" not in src  # the reading connector has no send path


# ---------------------------------------------------------------- dashboard


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_center_shows_uncertain_attempt_and_resolves_it(respx_mock, live):
    import sys
    from pathlib import Path

    from streamlit.testing.v1 import AppTest

    app_dir = Path(__file__).resolve().parent.parent / "app"
    if str(app_dir) not in sys.path:
        sys.path.insert(0, str(app_dir))
    app_id = make_app()
    mock_google(respx_mock, send_status=503, send_json={})
    out = gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert out["status"] == "uncertain"
    at = AppTest.from_file(str(app_dir / "pages/0_Application_Center.py"), default_timeout=60).run()
    assert not at.exception
    assert any("Send result unknown" in w.value for w in at.warning)
    assert any(b.label.endswith("Emergency stop") for b in at.button)  # always reachable
    at.button(key=f"no_{out['attempt_id']}").click().run()
    assert not at.exception
    with session_scope() as s:
        a = s.get(SendAttempt, out["attempt_id"])
        assert a.status == "void" and a.resolved_note == "confirmed not sent"


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_token_without_send_scope_is_caught_by_dry_run(respx_mock, live):
    """Google lets you untick 'Send email': the dry run must report it, not pass."""
    tok = mail.load_token(gmail_send.PROVIDER)
    mail.save_token(gmail_send.PROVIDER, {**tok, "scope": "openid https://www.googleapis.com/auth/userinfo.email"})
    app_id = make_app()
    route = mock_google(respx_mock)
    out = gmail_send.send_application(app_id, live, dry_run=True)
    assert out["would_send"] is False and any("gmail.send" in p for p in out["problems"])
    assert "WITHOUT gmail.send" in gmail_send.status(live)["authorization"]
    with pytest.raises(gmail_send.SendRefused, match="gmail.send"):
        gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)
    assert route.call_count == 0


@respx.mock(assert_all_mocked=True, assert_all_called=False)
def test_presend_check_flags_an_application_already_sent(respx_mock, live):
    from radar.tools.applications import presend_check

    app_id = make_app()
    mock_google(respx_mock)
    assert gmail_send.send_application(app_id, live, dry_run=False, confirmed_by_user=True)["status"] == "sent"
    assert any("already applied" in p for p in presend_check(app_id, live))
