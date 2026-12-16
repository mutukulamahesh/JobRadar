"""Regression tests for the independent-review defects (IMPLEMENTATION_CHECKLIST.md, section R1).

D-02  government ingest updates an existing job's sponsorship score (rescoring is triggered)
D-04  a name-only government match never attaches sponsorship; it is queued for review instead
D-06  backoff/circuit breaker for sources that never succeeded; failed government imports are retryable
"""

from __future__ import annotations

import shutil
from datetime import timedelta

import pytest

import radar.agents  # noqa: F401
import radar.tools  # noqa: F401
from radar.agents import ranking, sponsor_discovery
from radar.agents.common import BREAKER_THRESHOLD, circuit_state, is_due
from radar.db import session_scope
from radar.models import Company, GovFile, Job, MergeCandidate, utcnow
from radar.runtime import AgentContext, run_agent
from radar.tools import gov, kb
from tests.test_gov import make_lca_xlsx


@pytest.fixture
def clean_gov():
    for p in (gov.INBOX, gov.PARQUET):
        shutil.rmtree(p, ignore_errors=True)
        p.mkdir(parents=True, exist_ok=True)
    if gov.SPONSOR_DB.exists():
        gov.SPONSOR_DB.unlink()
    yield gov.INBOX


def _ingest():
    return run_agent(sponsor_discovery.NAME, sponsor_discovery.ALLOWED_TOOLS, lambda c: sponsor_discovery.run(c, {}),
                     workflow_run_id=None, task="test")


def _score():
    ctx = AgentContext(agent=ranking.NAME, allowed_tools=ranking.ALLOWED_TOOLS)
    return ctx.call("rank.score_pending")


def _job(company_id: int | None, name: str) -> int:
    with session_scope() as s:
        j = Job(source="greenhouse", external_id=f"x-{name}", company_id=company_id, company_name=name,
                title="Senior SDET", role_family="qa", role_relevance=1.0, track="fulltime", workplace="remote",
                is_us=True, content_hash="h", posted_at=utcnow())
        s.add(j)
        s.flush()
        return j.id


# ---------------------------------------------------------------- D-02


def test_gov_ingest_rescores_existing_job(clean_gov):
    # a company already known from another source, with a state on record -> LCA links on name+state
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    cid = ctx.call("kb.upsert_company", name="Acme Analytics, Inc.", source="yc", state="TX",
                   website="https://acme.example")["company_id"]
    jid = _job(cid, "Acme Analytics")
    _score()
    with session_scope() as s:
        j = s.get(Job, jid)
        before = j.score_components["sponsorship"]["score"]
        assert j.needs_scoring is False

    make_lca_xlsx(clean_gov / "LCA_Disclosure_Data_FY2026_Q1.xlsx")
    res = _ingest()
    assert res.status == "success", res.errors
    assert res.metrics["jobs_marked_for_rescoring"] >= 1

    with session_scope() as s:
        assert s.get(Job, jid).needs_scoring is True  # marked by update_company
        assert s.get(Company, cid).sponsor_status == "recent_lca"
    _score()
    with session_scope() as s:
        after = s.get(Job, jid).score_components["sponsorship"]["score"]
    assert after > before


def test_update_company_marks_only_on_ranking_fields():
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    cid = ctx.call("kb.upsert_company", name="Zed Corp", source="yc")["company_id"]
    jid = _job(cid, "Zed Corp")
    with session_scope() as s:
        s.get(Job, jid).needs_scoring = False
    assert ctx.call("kb.update_company", cid, {"hq_location": "Austin, TX"})["jobs_marked"] == 0
    with session_scope() as s:
        assert s.get(Job, jid).needs_scoring is False
    assert ctx.call("kb.update_company", cid, {"sponsor_status": "recent_lca"})["jobs_marked"] == 1
    with session_scope() as s:
        assert s.get(Job, jid).needs_scoring is True


# ---------------------------------------------------------------- D-04


def test_name_only_gov_match_is_kept_separate_for_review(clean_gov):
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    # known from HN with no state: an LCA filer of the same name may be a different legal entity
    hn_id = ctx.call("kb.upsert_company", name="Acme Analytics", source="hn")["company_id"]
    jid = _job(hn_id, "Acme Analytics")
    make_lca_xlsx(clean_gov / "LCA_Disclosure_Data_FY2026_Q1.xlsx")
    res = _ingest()
    assert res.status == "success", res.errors
    assert res.metrics["identity_pending_review"] >= 1

    with session_scope() as s:
        hn = s.get(Company, hn_id)
        assert (hn.sponsor_status or "unknown") == "unknown"  # nothing attached on a name match
        gov_co = s.query(Company).filter(Company.id != hn_id, Company.normalized_name == hn.normalized_name).one()
        assert gov_co.sponsor_status == "recent_lca"
        mc = s.query(MergeCandidate).filter_by(company_a=hn_id, company_b=gov_co.id).one()
        assert mc.evidence["reason"] == "same normalized name only"
        mc_id, gov_id = mc.id, gov_co.id

    # the user confirms the link -> sponsorship moves to the HN company, its job is rescored
    out = kb.resolve_merge_candidate(mc_id, "merge")
    assert out["ok"] and out["jobs_rescored"] >= 1
    with session_scope() as s:
        hn = s.get(Company, hn_id)
        assert hn.sponsor_status == "recent_lca" and hn.sponsor_link_confidence == 1.0
        assert s.get(Company, gov_id) is None
        assert s.get(Job, jid).needs_scoring is True


def test_merge_candidate_separate_keeps_both():
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    a = ctx.call("kb.upsert_company", name="Beta Labs", source="hn")["company_id"]
    b = ctx.call("kb.upsert_company", name="Beta Labs", source="lca", fein="11-1111111", state="CA")
    assert b["match"] == "new_pending_review"
    with session_scope() as s:
        mc_id = s.query(MergeCandidate).filter_by(company_a=a, company_b=b["company_id"]).one().id
    assert kb.resolve_merge_candidate(mc_id, "separate")["ok"]
    with session_scope() as s:
        assert s.get(Company, a) and s.get(Company, b["company_id"])
        assert s.get(MergeCandidate, mc_id).status == "separate"


def test_same_source_name_reuse_is_still_allowed():
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    a = ctx.call("kb.upsert_company", name="Gamma AI", source="hn")
    b = ctx.call("kb.upsert_company", name="Gamma AI", source="hn")
    assert b["company_id"] == a["company_id"] and not b["created"]


# ---------------------------------------------------------------- D-06


def test_never_succeeded_source_backs_off():
    now = utcnow()
    due, why = is_due(None, 30, failures=1, last_run=now - timedelta(minutes=5))
    assert not due and "retry in" in why  # was: "never run" -> due on every tick
    due, _ = is_due(None, 30, failures=1, last_run=now - timedelta(minutes=61))
    assert due
    assert is_due(None, 30)[0]  # truly never run


def test_circuit_breaker_open_then_half_open():
    now = utcnow()
    assert circuit_state(BREAKER_THRESHOLD - 1, now, now)[0] == "closed"
    assert circuit_state(BREAKER_THRESHOLD, now - timedelta(minutes=10), now)[0] == "open"
    assert circuit_state(BREAKER_THRESHOLD, now - timedelta(minutes=121), now)[0] == "half_open"
    due, why = is_due(now - timedelta(days=2), 30, failures=BREAKER_THRESHOLD, last_run=now - timedelta(minutes=10))
    assert not due and "circuit open" in why


def test_failed_gov_import_is_retried_then_stops_then_manual_retry():
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    common = dict(path="x.xlsx", kind="LCA", fiscal_year=2026)
    ctx.call("kb.record_gov_file", sha256="h1", status="processing", stage="converting", **common)
    ctx.call("kb.record_gov_file", sha256="h1", status="failed", error="boom")
    assert "h1" not in ctx.call("kb.gov_known_hashes")  # attempt 1 failed -> retried
    for _ in range(2):
        r = ctx.call("kb.record_gov_file", sha256="h1", status="processing", stage="converting")
        ctx.call("kb.record_gov_file", sha256="h1", status="failed", error="boom")
    assert r["attempts"] == 3
    assert "h1" in ctx.call("kb.gov_known_hashes")  # retry limit reached: no automatic retry
    with session_scope() as s:
        s.query(GovFile).filter_by(sha256="h1").one().retry_requested = True
    assert "h1" not in ctx.call("kb.gov_known_hashes")  # user clicked Retry


def test_interrupted_gov_import_is_resumed():
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    ctx.call("kb.record_gov_file", sha256="h2", path="y.xlsx", kind="LCA", status="processing", stage="aggregating")
    assert "h2" in ctx.call("kb.gov_known_hashes")  # fresh: still being worked on
    with session_scope() as s:
        s.query(GovFile).filter_by(sha256="h2").one().updated_at = utcnow() - timedelta(hours=2)
    assert "h2" not in ctx.call("kb.gov_known_hashes")


def test_board_circuit_gets_half_open_trial():
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    cid = ctx.call("kb.upsert_company", name="Delta Co", source="yc")["company_id"]
    ctx.call("kb.upsert_board", company_id=cid, ats="greenhouse", board_id="delta", careers_url="https://x",
             discovered_by="manual", confidence=1.0, validation_status="auto_ok", validation_note=None, interval_minutes=30)
    with session_scope() as s:
        from radar.models import CareerBoard

        b = s.query(CareerBoard).one()
        b.enabled, b.consecutive_failures = False, 8
        b.last_polled_at = utcnow() - timedelta(days=1)
        b.next_poll_at = utcnow() - timedelta(days=1)
    assert ctx.call("kb.count_boards_due") == 0  # recently failed: circuit open
    with session_scope() as s:
        from radar.models import CareerBoard

        s.query(CareerBoard).one().last_polled_at = utcnow() - timedelta(days=kb.BOARD_RECHECK_DAYS + 1)
    assert ctx.call("kb.count_boards_due") == 1  # half-open trial
