"""Regressions from the Phase 1-3 review on real data (sanitized: fictional agencies, people and domains).

Cases: SDET title cut at a dash, "Full-time • temp" contracts, job-board relay senders (Dice-style private email,
an application relay with a Reply-To), titles split across lines, conflicting titles, recipient confirmation,
resume outcomes (missing / weak fit / ambiguous / auto), clarification emails without a resume, vendor exclusions.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from radar.config import load_config
from radar.tools import compose, exclusions, resumes
from radar.tools.applications import assess, recipient
from radar.tools.email_parse import _title_of, _vendor_company, clean_subject, company_label, parse_message, registrable
from radar.tools.intel import email_title_company
from radar.tools.text import parse_requirement


@pytest.fixture
def cfg():
    c = copy.deepcopy(load_config())
    c["application"]["sender_name"] = "Test Candidate"
    return c


# ---------------------------------------------------------------- titles


def test_sdet_title_after_a_dash_is_kept():
    subj = "New Opportunity: Software Developer – Expert / SDET- Software Developer Engineer Test in Remote In Austin, TX"
    assert clean_subject(subj) == "Software Developer – Expert / SDET"
    assert compose.clean_title("Software Developer – Expert / SDET") == "Software Developer – Expert / SDET"
    # a location / arrangement after the dash is still cut
    assert clean_subject("Lead QA Engineer - Remote") == "Lead QA Engineer"
    assert compose.clean_title("Lead QA Engineer – Remote") == "Lead QA Engineer"


def test_title_heading_continues_on_next_line():
    assert _title_of("Hi,\nTitle: Agentic\nAI QA Engineer\nLocation: Austin, TX") == "Agentic AI QA Engineer"
    assert _title_of("Job Title: QA Lead\nLocation: Remote") == "QA Lead"


def test_stored_titles_only_extend_never_invent():
    meta = {"subject": "New Opportunity: Software Developer – Expert / SDET- Software Developer Engineer Test in Remote"}
    j = SimpleNamespace(title="Software Developer", company_name="Agencyco", description_text="", mail_meta=meta)
    assert email_title_company(j)[0] == "Software Developer – Expert / SDET"
    # location, list-count or junk extensions are refused
    j = SimpleNamespace(title="Cloud Engineer", company_name="Agencyco", description_text="",
                        mail_meta={"subject": "Cloud Engineer for MTA New York State"})
    assert email_title_company(j)[0] == "Cloud Engineer"
    j = SimpleNamespace(title="3 New Jobs", company_name="Board", description_text="", mail_meta={"subject": "3 New Jobs - Jobs with 'qa'"})
    assert email_title_company(j)[0] == "3 New Jobs"


def test_full_time_temp_is_a_contract():
    r = parse_requirement("Software Developer\nFull-time • temp ( 12 months )\n$71.00 to $79.00 /hr")
    assert r.track == "contract"
    assert parse_requirement("Full-time/Contract").track == "fulltime"  # either option: unchanged
    assert parse_requirement("Full-time permanent role with benefits").track == "fulltime"


# ---------------------------------------------------------------- companies (never guessed)


def test_registrable_domain_and_relays():
    assert registrable("applications.simpleapply.ai") == "simpleapply.ai"
    assert registrable("mail.vendor.co.in") == "vendor.co.in"
    assert company_label("user.dice.com") is None and company_label("applications.simpleapply.ai") is None
    assert company_label("mail.agencyco.com") == "Agencyco"
    assert _vendor_company("relay123@user.dice.com") == "Unknown (recruiter email)"
    assert _vendor_company("x@applications.simpleapply.ai", "Thanks,\nAsha\nE-Mail: asha@codeco.com") == "Codeco"


def test_relay_sender_uses_reply_to_or_signature():
    posts = parse_message(subject="QA Automation Consultant", sender="Jobs <apply@applications.simpleapply.ai>", date=None,
                          text="Title: QA Automation Consultant\nDuration: 6 months\nRate: $60/hr", reply_to="asha@teamco.com")
    assert posts[0]["company"] == "Teamco"
    j = SimpleNamespace(title="QA Lead", company_name="User", description_text="Thanks & Regards\nRavi\nE-Mail: ravi@codeco.com",
                        mail_meta={"from_email": "relay1@user.dice.com"})
    assert email_title_company(j)[1] == "Codeco"
    j = SimpleNamespace(title="QA Lead", company_name="Applications", description_text="",
                        mail_meta={"from_email": "a@applications.simpleapply.ai"})
    assert email_title_company(j)[1] == "Unknown (recruiter email)"
    j = SimpleNamespace(title="QA Lead", company_name="Big Bank", description_text="Client: Big Bank",
                        mail_meta={"from_email": "relay1@user.dice.com"})
    assert email_title_company(j)[1] == "Big Bank"  # read from the email: kept


# ---------------------------------------------------------------- recipients and titles need confirmation


def rjob(**kw):
    base = {"source": "email", "mail_meta": {}, "contact_email": None, "contact_name": None, "apply_url": None}
    return SimpleNamespace(**{**base, **kw})


def test_conflicting_or_relay_recipients_need_review(cfg):
    r = recipient(rjob(mail_meta={"from_email": "a@applications.simpleapply.ai", "reply_to": "asha@teamco.com"}), cfg, set())
    assert not r["ok"] and "another domain" in r["reason"] and "asha@teamco.com" in r["candidates"]
    r = recipient(rjob(mail_meta={"from_email": "relay1@user.dice.com"}, contact_email="ravi@codeco.com"), cfg, set())
    assert not r["ok"] and "relay" in r["reason"] and set(r["candidates"]) == {"relay1@user.dice.com", "ravi@codeco.com"}
    # same-domain Reply-To is fine
    r = recipient(rjob(mail_meta={"from_email": "ats@agencyco.com", "reply_to": "asha@agencyco.com"}), cfg, set())
    assert r["ok"] and r["email"] == "asha@agencyco.com"
    # your confirmation resolves it
    confirmed = SimpleNamespace(recipient_source="confirmed", recipient_email="ravi@codeco.com", recipient_name=None)
    r = recipient(rjob(mail_meta={"from_email": "relay1@user.dice.com"}, contact_email="ravi@codeco.com"), cfg, set(), confirmed)
    assert r["ok"] and r["email"] == "ravi@codeco.com" and r["source"] == "confirmed"
    # a confirmed own address is still refused
    mine = SimpleNamespace(recipient_source="confirmed", recipient_email="me@mail.example", recipient_name=None)
    assert not recipient(rjob(mail_meta={"from_email": "x@agencyco.com"}), cfg, {"me@mail.example"}, mine)["email"] == "me@mail.example"


def test_title_status():
    assert compose.title_status("Agentic", "")[1]  # no role
    assert compose.title_status("Java Developer", "Senior SDET - Remote")[1]  # conflicts with the subject
    assert compose.title_status("Quality Engineering Lead / Test Lead", "QE Automation Lead at N/A")[1] is None
    assert compose.title_status("Java Developer", "Senior SDET - Remote", confirmed="Senior SDET") == ("Senior SDET", None)


def rj(**kw):
    base = dict(id=1, source="email", title="Senior SDET", company_name="Agency", track="contract", arrangement="c2c", c2c_status="confirmed",
                sponsorship_status="unknown", exclusion_status="none", exclusion_reason=None, eligibility_blocker=None,
                qa_class="qa", qa_reasons=[], resume_id=3, resume_recommendation="auto", resume_reason="SDET fits", score=70.0,
                mail_meta={"from_email": "priya@agency.example", "from_name": "Priya", "subject": "Senior SDET - Remote"},
                contact_email="priya@agency.example", contact_name="Priya", apply_url=None, requirement_key="r1")
    return SimpleNamespace(**{**base, **kw})


def test_readiness_title_and_recipient_review(cfg):
    assert assess(rj(), None, None, cfg, set()).category == "ready_to_apply"
    r = assess(rj(title="Java Developer"), None, None, cfg, set())
    assert r.category == "needs_manual_review" and any(x.startswith("title:") for x in r.reasons)
    ok = SimpleNamespace(id=9, status="shortlisted", resume_id=None, reject_reason=None, applied_at=None, confirmed_title="Senior SDET",
                         recipient_source=None, recipient_email=None)
    assert assess(rj(title="Java Developer"), ok, None, cfg, set()).category == "ready_to_apply"
    r = assess(rj(mail_meta={"from_email": "relay1@user.dice.com", "subject": "Senior SDET"}, contact_email=None), None, None, cfg, set())
    assert r.category == "needs_manual_review" and any("relay" in x for x in r.reasons)


@pytest.mark.parametrize("rec,cat", [("missing", "resume_missing"), ("weak_fit", "needs_manual_review"),
                                     ("ambiguous", "needs_manual_review"), ("manual", "needs_manual_review"), ("auto", "ready_to_apply")])
def test_resume_outcomes_map_to_categories(cfg, rec, cat):
    job = rj(resume_recommendation=rec, resume_id=None if rec == "missing" else 3)
    assert assess(job, None, None, cfg, set()).category == cat


# ---------------------------------------------------------------- resume outcomes

ARCH = {"id": 1, "key": "qa_architect", "label": "QA Architect", "role_families": ["qa_architect", "qa_lead"], "seniority": "architect",
        "skills": ["selenium", "playwright", "java", "api_testing", "framework_design", "ci_cd", "leadership", "test_automation"]}
AIQA = {"id": 2, "key": "ai_qa", "label": "AI QA", "role_families": ["ai_qa"], "seniority": "senior",
        "skills": ["python", "playwright", "selenium", "java", "api_testing", "llm_evaluation", "test_automation", "cypress"]}
SDET = {"id": 3, "key": "sdet", "label": "SDET", "role_families": ["sdet"], "seniority": "senior",
        "skills": ["java", "playwright", "selenium", "api_testing", "test_automation", "cypress"]}
SDET2 = {**SDET, "id": 4, "label": "SDET (Java)"}
TA = {"id": 5, "key": "test_automation", "label": "Test Automation", "role_families": ["test_automation"], "seniority": "senior",
      "skills": ["java", "playwright", "selenium", "api_testing", "test_automation", "cypress"]}
NOCFG = {"application": {}}


def test_strong_skills_with_incompatible_role_is_missing():
    job = {"title": "Senior SDET", "qa_class": "qa", "skills": ["java", "playwright", "selenium", "api_testing", "test_automation", "cypress"]}
    r = resumes.select(job, [ARCH, AIQA], NOCFG)  # every skill matches, but neither resume is an SDET resume
    assert r["recommendation"] == "missing" and r["resume_id"] is None and "Upload a SDET resume" in r["reason"]


def test_correct_resume_is_auto():
    job = {"title": "Senior SDET", "qa_class": "qa", "skills": ["java", "playwright", "selenium", "api_testing", "test_automation"]}
    r = resumes.select(job, [ARCH, AIQA, SDET], NOCFG)
    assert r["recommendation"] == "auto" and r["resume_id"] == 3


def test_related_family_is_weak_fit():
    job = {"title": "Senior SDET", "qa_class": "qa", "skills": ["java", "playwright", "selenium", "api_testing", "test_automation"]}
    r = resumes.select(job, [ARCH, TA], NOCFG)  # Test Automation is related to SDET, not the same
    assert r["recommendation"] == "weak_fit" and r["resume_id"] == 5


def test_level_far_apart_is_weak_fit():
    junior = {**ARCH, "id": 9, "label": "QA Lead (junior)", "role_families": ["qa_lead"], "seniority": "junior"}
    job = {"title": "QA Lead", "qa_class": "qa", "skills": ["selenium", "java", "api_testing", "leadership"]}
    r = resumes.select(job, [junior], NOCFG)
    assert r["recommendation"] == "weak_fit" and "level differs" in r["reason"]


def test_two_similar_resumes_are_ambiguous():
    job = {"title": "Senior SDET", "qa_class": "qa", "skills": ["java", "playwright", "selenium", "api_testing", "test_automation"]}
    r = resumes.select(job, [SDET, SDET2], NOCFG)
    assert r["recommendation"] == "ambiguous" and "SDET (Java)" in r["reason"]


def test_thresholds_are_config_not_lowered():
    c = load_config()["application"]
    assert c["min_resume_score"] == 0.35 and c["auto_resume_score"] == 0.55


# ---------------------------------------------------------------- composer


def job_for(**kw):
    base = {"id": 11, "title": "Senior SDET", "track": "contract", "arrangement": "contract_unspecified", "c2c_status": "unknown",
            "sponsorship_status": "unknown", "workplace": "remote", "is_dfw": False, "mail_meta": {"subject": "Senior SDET - Remote"},
            "matched": ["playwright", "java", "kubernetes"]}
    return {**base, **kw}


RES = {"id": 3, "label": "SDET", "skills": ["playwright", "java", "api_testing"]}


def test_clarification_email_has_no_attachment(cfg):
    out = compose.compose(job_for(), RES, {"name": "Priya Shah"}, cfg)
    assert out["attach_resume"] is False and out["asks"] == "c2c" and out["ok"], out["checks"]
    assert "attached" not in out["body"].lower() and "C2C is an option" in out["body"]
    assert "Thank you for sharing" not in out["body"] and "Kubernetes" not in out["body"]


def test_confirmed_c2c_and_fulltime_attach_the_resume(cfg):
    for j in (job_for(c2c_status="confirmed", arrangement="c2c"), job_for(track="fulltime", arrangement="fulltime", c2c_status=None)):
        out = compose.compose(j, RES, {"name": "Priya Shah"}, cfg)
        assert out["attach_resume"] is True and "attached" in out["body"].lower() and out["ok"], out["checks"]


def test_wording_varies_by_job_but_is_stable(cfg):
    bodies = {compose.compose(job_for(id=i, c2c_status="confirmed", arrangement="c2c"), RES, {"name": "Priya"}, cfg)["body"]
              for i in range(12)}
    assert len(bodies) >= 2  # a few natural variants
    a = compose.compose(job_for(id=5), RES, {"name": "Priya"}, cfg)["body"]
    assert a == compose.compose(job_for(id=5), RES, {"name": "Priya"}, cfg)["body"]


def test_c2c_sentence_does_not_repeat_interested(cfg):
    for i in range(10):
        b = compose.compose(job_for(id=i, c2c_status="confirmed", arrangement="c2c"), RES, {"name": "Priya"}, cfg)["body"]
        assert b.lower().count("interested") <= 1, b


def test_checks_catch_unverified_claims(cfg):
    body = "Hi Priya,\n\nI'm interested in the Senior SDET position on a C2C basis.\n\nThanks,\nTest Candidate\n"
    c = compose.check_body(body, [], RES, cfg, "Test Candidate", attach=False, c2c_ok=False)
    assert not c["no_unverified_c2c_claim"]["ok"]
    body2 = "Hi Priya,\n\nPlease find my resume attached.\n\nThanks,\nTest Candidate\n"
    assert not compose.check_body(body2, [], RES, cfg, "Test Candidate", attach=False)["attachment_matches_text"]["ok"]


# ---------------------------------------------------------------- exclusions: vendor role


@pytest.fixture
def ex_cfg():
    return {"exclusions": {"employers": [{"name": "NovaStar", "aliases": ["Nova Star", "NovaStar LLC"],
                                          "domains": ["novastar.example"], "emails": []}]}}


@pytest.mark.parametrize("text,status", [
    ("We are hiring through our vendor NovaStar for this client.", "excluded"),
    ("NovaStar LLC is the prime vendor for this requirement.", "excluded"),
    ("Staffing Vendor: NovaStar", "excluded"),
    ("Implementation Partner - NovaStar LLC", "excluded"),
    ("Submitted on behalf of NovaStar.", "excluded"),
    ("Experience migrating from NovaStar products is a plus.", "none"),
    ("We compete with NovaStar.", "none"),
])
def test_vendor_role_in_text(ex_cfg, text, status):
    r = exclusions.check({"description_text": f"Senior SDET\n{text}", "company_name": "Agencyco"}, ex_cfg)
    assert r.status == status, r.reason


def test_configured_domain_excludes(ex_cfg):
    r = exclusions.check({"description_text": "Senior SDET", "company_name": "Agencyco",
                          "mail_meta": {"from_email": "ravi@mail.novastar.example"}}, ex_cfg)
    assert r.status == "excluded" and "configured domain" in r.reason


def test_hn_free_text_role_needs_testing_work(cfg):
    from radar.tools.intel import build_job_fields

    header = "Monitorco | https://monitor.example | REMOTE | Full-time"
    desc = (header + "\nWe build monitoring as code, powered by Playwright. Open roles: Senior Product Engineer, Support Engineer.")
    f = build_job_fields(cfg=cfg, source="hn", external_id="x", title=header, company_name="Monitorco", description=desc,
                         free_text_roles=True)
    assert f["qa_class"] == "non_qa"
    qa = build_job_fields(cfg=cfg, source="hn", external_id="y", title="Testco | Senior QA Engineer | REMOTE", company_name="Testco",
                          description="Senior QA Engineer: own our Playwright test automation framework and regression suite.",
                          free_text_roles=True)
    assert qa["qa_class"] == "qa"


# ---------------------------------------------------------------- full-time via a staffing firm: who is the employer?


@pytest.mark.parametrize("text,asks", [
    ("Full-time role with our client in Dallas. Skills: Playwright.", True),
    ("Client: a large bank. Full Time position. Selenium, Java.", True),
    ("Full-time role with our client. This is a direct hire with the client.", False),
    ("Full-time with our client, on our W2 payroll... we are a staffing company. Full-time with us.", False),
    ("Contract to hire with our client.", False),
    ("Join our QA team building payments software.", False),   # no staffing language: maybe the employer itself
    ("Urgent Requirement || Automation Tester. I found your profile on Job Portal. Duration: Fulltime Permanent", True),
])
def test_payroll_question_for_fulltime_staffing(text, asks):
    from radar.tools.compose import asks_payroll, compose

    job = {"id": 9, "title": "QA Lead", "track": "fulltime", "arrangement": "fulltime", "text": text, "matched": [],
           "mail_meta": {"subject": "QA Lead"}}
    assert asks_payroll(job) is asks
    body = compose(job, {"id": 1, "label": "QA", "skills": []}, {"email": "r@agencyco.example", "name": "Ravi"},
                   {"application": {"sender_name": "Test Candidate"}})["body"]
    assert ("payroll" in body) is asks
    assert ("payroll" in compose({**job, "track": "contract", "c2c_status": "confirmed"}, None,
                                 {"email": "r@agencyco.example", "name": "Ravi"}, {"application": {}})["body"]) is False


def test_relay_recipient_offers_the_signature_address_for_confirmation():
    from types import SimpleNamespace

    from radar.tools.applications import recipient

    job = SimpleNamespace(source="email", contact_email="abc-def@user.dice.com", contact_name=None, apply_url=None,
                          description_text="Rate: $70/hr on C2C. Thanks, Ravi. E-Mail: ravi@codeco.example. "
                                           "Reply to abc-def@user.dice.com or noreply@codeco.example",
                          mail_meta={"from_email": "abc-def@user.dice.com", "from_name": "Dice Recruiter", "subject": "QA Lead"})
    rec = recipient(job, {}, set())
    assert rec["ok"] is False and "relay" in rec["reason"]  # still needs your confirmation
    assert "ravi@codeco.example" in rec["candidates"] and "noreply@codeco.example" not in rec["candidates"]
    confirmed = SimpleNamespace(recipient_source="confirmed", recipient_email="ravi@codeco.example", recipient_name="Ravi")
    assert recipient(job, {}, set(), confirmed)["ok"] is True

