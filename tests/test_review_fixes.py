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
    # a company already known, with its FEIN on record (e.g. confirmed by the user) -> LCA links on FEIN.
    # (name + state alone is not conclusive: see test_name_state_from_other_source_goes_to_review)
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    cid = ctx.call("kb.upsert_company", name="Acme Analytics, Inc.", source="manual", fein="123456789", state="TX",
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


# ---------------------------------------------------------------- D-10 / D-11


def _row(case, status, visa, employer, title="Senior SDET", soc="15-1253", state="TX", fein="12-3456789"):
    return (case, status, visa, title, soc, employer, "", state, fein, "Dallas", "TX", "140000", "Year", "2026-01-15", "N")


def _directory(sql):
    import duckdb

    con = duckdb.connect(str(gov.SPONSOR_DB), read_only=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_failed_validation_file_never_reaches_directory(clean_gov):
    make_lca_xlsx(clean_gov / "LCA_Disclosure_Data_FY2026_Q1.xlsx")  # valid: 4 H-1B rows + 1 E-3 row
    # invalid: case statuses unrecognized -> fails validation; its employer must not be aggregated
    make_lca_xlsx(clean_gov / "LCA_Disclosure_Data_FY2026_Q2.xlsx",
                  [_row(f"I-200-26100-00000{i}", "Pending Review", "H-1B", "Bogus Corp", fein="99-9999999") for i in range(4)])
    res = _ingest()
    assert res.status == "partial", res
    assert any("case status values recognized" in e for e in res.errors)

    employers = {r[0] for r in _directory("SELECT employer_name FROM lca_employer")}
    assert "Bogus Corp" not in employers and any(e.startswith("Acme") for e in employers)
    published = sorted(p.name for p in gov.PARQUET.glob("*.parquet"))
    assert len(published) == 1 and published[0].startswith("LCA_2026_")
    assert any(p.name.endswith(".parquet") for p in gov.QUARANTINE.iterdir())

    with session_scope() as s:
        files = {g.path.rsplit("_", 1)[-1]: g for g in s.query(GovFile)}
        q1, q2 = files["Q1.xlsx"], files["Q2.xlsx"]
        assert q1.status == "ingested" and q2.status == "failed"
        assert q2.validation["case status values recognized"]["ok"] is False and q2.rows == 4
        # accepted/rejected counts are the rows actually used
        assert q1.rows == 5 and q1.rows_accepted == 4
        assert q1.rejected == {"other visa class (E-3 etc.), not H-1B": 1}
        assert s.query(Company).filter(Company.name == "Bogus Corp").count() == 0
    used = _directory("SELECT sum(filings) FROM lca_employer")[0][0]
    assert used == q1.rows_accepted


def test_visa_class_exact_matching(clean_gov):
    rows = [
        _row("I-1", "Certified", "H-1B", "Exact Co", fein="11-0000001"),
        _row("I-2", "Certified", "h-1b", "Exact Co", fein="11-0000001"),  # case/punctuation normalized
        _row("I-3", "Certified", "H-1B1 Chile", "Chile Co", fein="11-0000002"),
        _row("I-4", "Certified", "H-1B1 Singapore", "Singapore Co", fein="11-0000003"),
        _row("I-5", "Certified", "E-3 Australian", "Aussie Co", fein="11-0000004"),
        _row("I-6", "Certified", "", "Blank Co", fein="11-0000005"),
        _row("I-7", "Certified", "TN", "Other Co", fein="11-0000006"),
    ]
    make_lca_xlsx(clean_gov / "LCA_Disclosure_Data_FY2026_Q3.xlsx", rows)
    res = _ingest()
    assert res.status == "success", res.errors
    got = dict(_directory("SELECT employer_name, certified FROM lca_employer"))
    assert got == {"Exact Co": 2}  # only H-1B, never H-1B1 / E-3 / missing / unknown
    with session_scope() as s:
        g = s.query(GovFile).one()
        assert g.rows == 7 and g.rows_accepted == 2
        assert g.rejected == {"H-1B1 (Chile/Singapore), not H-1B": 2, "other visa class (E-3 etc.), not H-1B": 2,
                              "missing visa class": 1}
    assert gov.normalize_visa_class("H-1B1 Chile") != gov.H1B_NORM
    assert gov.normalize_visa_class(" h-1b ") == gov.H1B_NORM


def test_reimport_failing_validation_withdraws_published_copy(clean_gov):
    make_lca_xlsx(clean_gov / "LCA_Disclosure_Data_FY2026_Q1.xlsx")
    assert _ingest().status == "success"
    published = list(gov.PARQUET.glob("*.parquet"))
    assert len(published) == 1
    ctx = AgentContext(agent="t", allowed_tools=["gov.*"])
    ctx.call("gov.quarantine_file", None, str(published[0]), "test: re-import failed validation")
    assert not list(gov.PARQUET.glob("*.parquet"))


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


def test_name_state_from_other_source_goes_to_review():
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    yc = ctx.call("kb.upsert_company", name="Acme Analytics", source="yc", state="TX")["company_id"]
    r = ctx.call("kb.upsert_company", name="Acme Analytics", source="lca", state="TX", fein="12-0000000")
    assert r["company_id"] != yc and r["match"] == "new_pending_review"
    with session_scope() as s:
        assert s.query(MergeCandidate).filter_by(company_a=yc).one().evidence["reason"] == "same normalized name and state only"
    # the same government employer seen again in another file (no FEIN that year) still links on name + state
    again = ctx.call("kb.upsert_company", name="Acme Analytics", source="perm", state="TX")
    assert again["company_id"] == r["company_id"]


# ---------------------------------------------------------------- D-12


def _stat(cid, program, fy, filings, certified, key, relevant=1):
    from radar.models import SponsorStat

    return SponsorStat(company_id=cid, program=program, fiscal_year=fy, filings=filings, certified_or_approved=certified,
                       relevant_title_count=relevant, source_file=f"gov:{key}")


def _two_companies():
    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    a = ctx.call("kb.upsert_company", name="Alpha Systems", source="manual", fein="111111111")["company_id"]
    b = ctx.call("kb.upsert_company", name="Alpha Systems LLC", source="manual", fein="222222222")["company_id"]
    return a, b


def test_merge_preserves_all_sponsorship_history():
    from radar.models import CompanyMergeLog, SponsorEvidence, SponsorStat

    a, b = _two_companies()
    with session_scope() as s:
        s.add(_stat(a, "LCA", 2025, 10, 9, "fein:111111111"))
        s.add(_stat(b, "PERM", 2026, 3, 2, "fein:222222222"))
        s.add(SponsorEvidence(company_id=b, program="PERM", case_number="G-100-26001-000001", job_title="SDET",
                              source_file="PERM_FY2026_Q1.xlsx"))
        s.get(Company, b).perm_history = True
    out = kb.merge_companies(a, b)
    assert out["ok"]
    with session_scope() as s:
        stats = {(st.program, st.fiscal_year): st for st in s.query(SponsorStat).filter_by(company_id=a)}
        assert set(stats) == {("LCA", 2025), ("PERM", 2026)}  # previously only LCA survived
        assert stats[("PERM", 2026)].certified_or_approved == 2
        assert s.query(SponsorEvidence).filter_by(company_id=a, case_number="G-100-26001-000001").count() == 1
        keep = s.get(Company, a)
        assert keep.perm_history and keep.sponsor_link_confidence == 1.0 and "PERM: 2 certified" in keep.sponsor_summary
        log = s.query(CompanyMergeLog).one()
        assert log.decision == "merge" and log.keep_id == a and log.drop_id == b
        assert log.details["stats_before"] == 2 and log.details["stats_after"] == 2
        assert log.details["moved"]["sponsor_evidence"] == 1


def test_merge_reconciles_overlaps_without_double_counting():
    from radar.models import CompanyMergeLog, SponsorStat

    a, b = _two_companies()
    with session_scope() as s:
        # same employer record attached to both (e.g. re-import) -> counted once
        s.add(_stat(a, "LCA", 2026, 10, 9, "fein:111111111"))
        s.add(_stat(b, "LCA", 2026, 10, 9, "fein:111111111"))
        # two different legal filers in the same year -> summed
        s.add(_stat(a, "LCA", 2025, 4, 4, "fein:111111111"))
        s.add(_stat(b, "LCA", 2025, 6, 5, "fein:222222222"))
    kb.merge_companies(a, b)
    with session_scope() as s:
        stats = {st.fiscal_year: st for st in s.query(SponsorStat).filter_by(company_id=a)}
        assert stats[2026].filings == 10 and stats[2026].certified_or_approved == 9
        assert stats[2025].filings == 10 and stats[2025].certified_or_approved == 9
        assert set(stats[2025].source_file[4:].split(";")) == {"fein:111111111", "fein:222222222"}
        d = s.query(CompanyMergeLog).one().details
        assert d["duplicates_skipped"] == 1 and d["summed"] == 1 and d["unresolved_overlaps"] == []


def test_merge_is_transactional(monkeypatch):
    from radar.tools import sponsorship

    a, b = _two_companies()
    with session_scope() as s:
        s.add(_stat(b, "PERM", 2026, 3, 2, "fein:222222222"))
    monkeypatch.setattr(sponsorship, "combine_stats", lambda rows: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        kb.merge_companies(a, b)
    with session_scope() as s:  # nothing half-moved
        assert s.get(Company, b) is not None
        from radar.models import SponsorStat

        assert s.query(SponsorStat).filter_by(company_id=b).count() == 1


def test_separate_decision_is_logged():
    from radar.models import CompanyMergeLog

    ctx = AgentContext(agent="t", allowed_tools=["kb.*"])
    a = ctx.call("kb.upsert_company", name="Zeta Labs", source="hn")["company_id"]
    b = ctx.call("kb.upsert_company", name="Zeta Labs", source="lca", fein="33-3333333", state="NY")["company_id"]
    with session_scope() as s:
        mc = s.query(MergeCandidate).filter_by(company_a=a, company_b=b).one().id
    kb.resolve_merge_candidate(mc, "separate")
    with session_scope() as s:
        assert s.query(CompanyMergeLog).filter_by(decision="separate", keep_id=a, drop_id=b).count() == 1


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
