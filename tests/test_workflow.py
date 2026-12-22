"""End-to-end multi-agent cycle with stubbed external sources (no network).

External-I/O tools are replaced in the registry; everything else is real: supervisor planning,
LangGraph fan-out/join, allowlists, KB writes, verification, matching, ranking, telemetry, checkpoints.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import timedelta

import pytest

import radar.agents  # noqa: F401
import radar.tools  # noqa: F401
from radar.config import DATA_DIR
from radar.connectors.base import RawJob
from radar.db import session_scope
from radar.graph import run_cycle
from radar.models import AgentRun, Application, Job, JobMatch, OutreachDraft, ToolCall, WorkflowRun, utcnow
from radar.runtime import TOOL_REGISTRY, AgentResult
from radar.tools.gov import INBOX as GOV_INBOX
from radar.tools.sources import inbox_dir

NOW = utcnow()

YC = [{"name": "Acme Analytics", "website": "https://acme.example.com", "isHiring": True, "status": "Active",
       "regions": ["United States of America"], "team_size": 120, "tags": ["AI"], "industries": ["B2B"],
       "stage": "Early", "batch": "W24", "one_liner": "AI analytics", "all_locations": "Dallas, TX, USA"},
      {"name": "Overseas Co", "website": "https://overseas.example.com", "isHiring": True, "status": "Active",
       "regions": ["Europe"], "team_size": 40, "all_locations": "Berlin, Germany"}]

HN_POSTS = [
    {"id": 9001, "created_at": (NOW - timedelta(days=2)).isoformat() + "Z",
     "text": "Globex | AI Evaluation Engineer | Remote (US) | Full-time | VISA | https://globex.example.com"
             "<p>Build LLM evaluation pipelines in Python. We sponsor visas.</p>"},
    {"id": 9002, "created_at": NOW.isoformat() + "Z",
     "text": "SEEKING WORK | Remote | QA architect<p>Resume/CV: example</p>"},
    {"id": 9003, "created_at": NOW.isoformat() + "Z",
     "text": "Initech | Senior Backend Engineer | NYC | Full-time<p>Go, Postgres.</p>"},
]

REQUIREMENT = """Subject: Urgent: Senior QA Automation Architect - Remote
Role: Senior QA Automation Architect
Location: Remote (US)
Duration: 12+ months contract
Rate: $70-75/hr on C2C
Playwright, TypeScript, API testing.
Thanks,
Priya Sharma
priya@vendorco.example.com
"""


def gh_jobs(ctx, board_id):
    return ([RawJob(external_id="gh-1", title="Senior SDET", location="Plano, TX", employment_type="Full-time",
                    description_text="Playwright and Python. Visa sponsorship is available. $150K - $180K.",
                    apply_url="https://job-boards.greenhouse.io/acme/jobs/1", posted_at=NOW - timedelta(hours=3),
                    salary_min=150000, salary_max=180000),
             RawJob(external_id="gh-2", title="QA Lead", location="London, UK", description_text="Selenium",
                    apply_url="https://job-boards.greenhouse.io/acme/jobs/2", posted_at=NOW - timedelta(hours=3))], 7)


@pytest.fixture
def stubs(monkeypatch):
    shutil.rmtree(inbox_dir(), ignore_errors=True)
    shutil.rmtree(GOV_INBOX, ignore_errors=True)
    inbox_dir().mkdir(parents=True, exist_ok=True)
    (inbox_dir() / "req1.txt").write_text(REQUIREMENT, encoding="utf-8")

    def stub(name, fn):
        monkeypatch.setattr(TOOL_REGISTRY[name], "fn", fn)

    stub("yc.fetch_hiring", lambda ctx: YC)
    stub("hn.find_hiring_threads", lambda ctx, months_back=2: [{"id": 100, "title": "Ask HN: Who is hiring? (December 2026)",
                                                                "created_at": NOW.isoformat()}])
    stub("hn.fetch_thread", lambda ctx, thread_id: HN_POSTS)
    stub("careers.scan_website", lambda ctx, url: {"boards": [("greenhouse", "acme")] if "acme" in url else [], "note": None})
    stub("careers.probe_slugs", lambda ctx, name, domain=None: [])
    stub("ats.greenhouse.fetch_jobs", gh_jobs)
    stub("verify.check_links", lambda ctx, limit=30, resolver=None: {"checked": 0, "open_confirmed": 0, "link_accessible": 0,
                                                                     "unknown": 0, "closed": 0, "not_fetched": 0})
    return stub


def statuses(result):
    return {a: s for a, s, _ in result["results"]}


def test_full_cycle_end_to_end(stubs):
    res = run_cycle(trigger="manual")
    st = statuses(res)
    for agent in ("startup_discovery", "contract_discovery", "sponsor_discovery", "career_monitoring",
                  "data_verification", "resume_matching", "opportunity_ranking", "notification"):
        assert agent in st, f"{agent} did not run: {st}"
        assert st[agent] in ("success", "skipped"), (agent, st[agent], res)

    with session_scope() as s:
        wr = s.get(WorkflowRun, res["workflow_run_id"])
        assert wr.status == "success" and wr.plan and wr.ended_at

        jobs = {j.title: j for j in s.query(Job)}
        # sources: ATS (career agent), HN (contract agent), email requirement (contract agent)
        assert {"Senior SDET", "QA Lead", "AI Evaluation Engineer", "Senior QA Automation Architect"} <= set(jobs)
        assert "Senior Backend Engineer" not in jobs  # irrelevant role filtered
        assert not any("SEEKING" in t for t in jobs)  # job-seeker post skipped

        sdet = jobs["Senior SDET"]
        assert sdet.track == "fulltime" and sdet.is_dfw and sdet.sponsorship_status == "explicit_yes"
        assert sdet.score is not None and sdet.eligibility_blocker is None and sdet.verification_status == "verified"

        req = jobs["Senior QA Automation Architect"]
        assert req.track == "contract" and req.arrangement == "c2c" and req.rate_min == 70
        assert req.contact_name == "Priya Sharma" and req.contact_name in req.description_text  # grounded
        assert "sponsorship" not in req.score_components  # contract track never uses FT sponsorship criteria

        assert jobs["QA Lead"].eligibility_blocker == "location outside the US" and jobs["QA Lead"].score <= 20
        assert jobs["AI Evaluation Engineer"].sponsorship_status == "explicit_yes"

        # matching only ever claims skills that are in the job
        for m in s.query(JobMatch):
            assert set(m.matched_skills) <= set(s.get(Job, m.job_id).skills)

        # structured handoffs: every finished agent run re-validates against the contract
        for r in s.query(AgentRun).filter(AgentRun.workflow_run_id == wr.id):
            AgentResult(agent=r.agent, status=r.status, summary=r.summary or "",
                        metrics=(r.output_summary or {}).get("metrics", {}), errors=r.errors or [])
        assert s.query(ToolCall).count() > 0

    # LangGraph checkpoint persisted for this cycle's thread
    con = sqlite3.connect(DATA_DIR / "checkpoints.db")
    threads = {t for (t,) in con.execute("SELECT DISTINCT thread_id FROM checkpoints")}
    con.close()
    assert any(t.startswith(f"cycle-{res['workflow_run_id']}-") for t in threads)


def test_second_cycle_is_incremental(stubs):
    run_cycle(trigger="manual")
    with session_scope() as s:
        n_jobs = s.query(Job).count()
    res = run_cycle(trigger="schedule")
    st = statuses(res)
    # sources are not due yet -> the supervisor skips discovery; nothing is duplicated
    assert st.get("startup_discovery", "skipped") == "skipped"
    assert st.get("contract_discovery", "skipped") == "skipped"
    with session_scope() as s:
        assert s.query(Job).count() == n_jobs


def test_failing_source_gives_partial_not_failed(stubs):
    def down(ctx, months_back=2):
        raise RuntimeError("HN API unavailable")

    stubs("hn.find_hiring_threads", down)
    res = run_cycle(trigger="manual")
    st = statuses(res)
    assert st["contract_discovery"] == "partial"  # email still processed
    assert st["opportunity_ranking"] in ("success", "skipped") and st["notification"] in ("success", "skipped")
    with session_scope() as s:
        wr = s.get(WorkflowRun, res["workflow_run_id"])
        assert wr.status == "partial"
        assert s.query(Job).filter(Job.title == "Senior QA Automation Architect").count() == 1
        cd = s.query(AgentRun).filter_by(agent="contract_discovery").one()
        assert any("HN API unavailable" in e for e in cd.errors)


def test_paused_agent_is_skipped(stubs):
    from radar.models import AgentControl

    with session_scope() as s:
        s.add(AgentControl(agent="startup_discovery", paused=True))
    res = run_cycle(trigger="manual")
    assert statuses(res).get("startup_discovery", "skipped") == "skipped"
    with session_scope() as s:
        wr = s.get(WorkflowRun, res["workflow_run_id"])
        assert "startup_discovery" not in wr.plan and "paused" in str(wr.plan_reasons.get("startup_discovery", ""))
        # Acme's board is only known through YC, so its ATS job must not appear while YC discovery is paused
        assert s.query(Job).filter(Job.title == "Senior SDET").count() == 0


def test_stored_jobs_are_rederived_after_parser_or_config_change(stubs):
    from radar.models import SourceState

    run_cycle(trigger="manual")
    with session_scope() as s:
        # simulate rows written by an older parser: wrong is_us, and a title a newer exclude rule rejects
        sdet = s.query(Job).filter(Job.title == "Senior SDET").one()
        sdet.is_us, sdet.skills = None, []
        hn = s.query(Job).filter(Job.title == "AI Evaluation Engineer").one()
        hn.title, hn.role_family = "Senior RF Test Engineer", "qa_architecture"
        hn.description_text = (hn.description_text.replace("AI Evaluation Engineer", "Senior RF Test Engineer", 1)
                               .replace("Build LLM evaluation pipelines in Python.", "Test antennas in our lab."))
        s.get(SourceState, "parser").cursor = {"key": "old"}
    res = run_cycle(trigger="manual")
    dv = next(sm for a, _, sm in res["results"] if a == "data_verification")
    assert "re-derived" in dv
    with session_scope() as s:
        sdet = s.query(Job).filter(Job.external_id == "gh-1").one()
        assert sdet.is_us is True and "playwright" in sdet.skills and sdet.score is not None
        rf = s.query(Job).filter(Job.source == "hn", Job.external_id == "9001").one()
        assert rf.status == "filtered" and rf.role_family is None
    # nothing to do on the next cycle: the parser key is current
    res = run_cycle(trigger="manual")
    assert "re-derived" not in next(sm for a, _, sm in res["results"] if a == "data_verification")


def test_unchanged_job_is_rescored_after_interval(stubs):
    """D-09: freshness decays, so a job nobody touched must still be rescored once the interval passes,
    through the real workflow (verification -> routing -> matching -> ranking)."""
    run_cycle(trigger="manual")
    with session_scope() as s:
        sdet = s.query(Job).filter(Job.external_id == "gh-1").one()
        assert sdet.needs_scoring is False
        old = utcnow() - timedelta(hours=8)  # default rescore_every_hours = 6
        sdet.scored_at, sdet.score = old, 1.0  # stale score that a rescore must replace
        jid = sdet.id
        # everything else was scored just now
    res = run_cycle(trigger="schedule")  # sources not due: no discovery, no content changes
    st = statuses(res)
    assert st.get("opportunity_ranking") == "success", st
    with session_scope() as s:
        ver = s.query(AgentRun).filter_by(workflow_run_id=res["workflow_run_id"], agent="data_verification").one()
        assert (ver.output_summary or {}).get("metrics", {}).get("to_score", 0) >= 1
        sdet = s.get(Job, jid)
        assert sdet.scored_at > old + timedelta(hours=7) and sdet.score != 1.0
    # and nothing is due right after: routing skips matching/ranking
    res = run_cycle(trigger="schedule")
    assert "opportunity_ranking" not in statuses(res)


def test_outreach_requires_human_approval(stubs):
    from radar.models import Resume
    from radar.outreach import DraftRefused, resume_outreach, start_outreach

    run_cycle(trigger="manual")
    with session_scope() as s:
        job = s.query(Job).filter(Job.title == "Senior SDET").one()
        app = Application(job_id=job.id, status="shortlisted")
        s.add(app)
        s.flush()
        app_id, job_id = app.id, job.id
    # an employer-portal job without a resume never gets an email draft
    with pytest.raises(DraftRefused):
        start_outreach(app_id, "email")
    with session_scope() as s:
        r = Resume(profile="sdet", filename="sdet.pdf", sha256="x" * 64, skills=["playwright", "python", "api_testing"],
                   label="SDET", role_families=["sdet"], seniority="senior")
        s.add(r)
        s.flush()
        job = s.get(Job, job_id)
        job.source, job.skills = "email", ["playwright", "python", "api_testing", "kubernetes"]
        job.mail_meta = {"from_email": "priya@agency.example.com", "from_name": "Priya Sharma", "subject": "Senior SDET - Remote"}
        s.get(Application, app_id).resume_id = r.id
    out = start_outreach(app_id, "email")
    assert out["interrupt"], "graph must pause for approval"
    with session_scope() as s:
        d = s.query(OutreachDraft).filter_by(application_id=app_id).one()
        assert d.status == "pending_approval" and d.method == "compose_v1"
        assert s.get(Application, app_id).status == "shortlisted"  # nothing happens before approval
        assert "Senior SDET" in d.body and d.body.startswith("Hi Priya,")
        assert d.recipient == "priya@agency.example.com" and d.subject == "Re: Senior SDET - Remote"
        assert "Kubernetes" not in d.body  # only skills in the resume
    resume_outreach(app_id, "email", "approve")
    with session_scope() as s:
        assert s.query(OutreachDraft).filter_by(application_id=app_id).one().status == "approved"
        assert s.get(Application, app_id).status == "application_prepared"