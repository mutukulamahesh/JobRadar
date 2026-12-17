"""D-03 (accurate deduplication) and D-05 (live availability) regression tests."""

from __future__ import annotations

from datetime import timedelta

import httpx
import respx

import radar.agents  # noqa: F401
import radar.tools  # noqa: F401
from radar.agents import verification
from radar.db import session_scope
from radar.models import CareerBoard, Company, Job, utcnow
from radar.runtime import AgentContext
from radar.tools.scoring import is_duplicate


def J(title, company="Globex", location="Remote", **kw):
    return {"company": company, "title": title, "location": location, **kw}


# ---------------------------------------------------------------- D-03 is_duplicate


def test_sdet_seniority_variants_are_distinct():
    titles = ["SDET", "Senior SDET", "SDET II", "SDET III", "Lead SDET", "Staff SDET"]
    for i, a in enumerate(titles):
        for b in titles[i + 1:]:
            assert is_duplicate(J(a), J(b))[0] is False, (a, b)


def test_equivalent_seniority_spellings_match():
    assert is_duplicate(J("Sr. SDET"), J("Senior SDET"))[0]
    assert is_duplicate(J("SDET II"), J("SDET 2"))[0]


def test_same_board_listings_are_distinct_requisitions():
    a = J("SDET", source="greenhouse", board_id=3, external_id="1")
    b = J("SDET", source="greenhouse", board_id=3, external_id="2")
    assert is_duplicate(a, b) == (False, "distinct requisitions on the same board")
    assert is_duplicate(a, dict(a))[0] is True  # the same record


def test_requisition_ids_decide():
    assert is_duplicate(J("SDET", description="Req ID: 4471"), J("SDET", description="Requisition #4471"))[0]
    assert not is_duplicate(J("SDET", description="Req ID: 4471"), J("SDET", description="Req ID: 9999"))[0]


def test_same_apply_url_across_sources():
    a = J("QA Lead", source="hn", apply_url="https://jobs.lever.co/globex/abc?utm_source=hn")
    b = J("Quality Lead", source="lever", apply_url="https://jobs.lever.co/globex/abc/")
    assert is_duplicate(a, b)[0]


def test_descriptions_separate_same_title_jobs():
    long_a = "Own Playwright test automation for our payments platform, CI in GitHub Actions, contract testing. " * 4
    long_b = "Validate dbt models and Snowflake pipelines, write Great Expectations suites for the data warehouse. " * 4
    assert not is_duplicate(J("QA Engineer", description=long_a), J("QA Engineer", description=long_b))[0]
    assert is_duplicate(J("QA Engineer", description=long_a), J("QA Engineer", description=long_a + " Apply now."))[0]


# ---------------------------------------------------------------- D-03 grouping in the workflow


def _add(**kw) -> int:
    base = dict(company_name="Globex", title="SDET", role_family="qa", role_relevance=1.0, track="fulltime",
                workplace="remote", location="Remote", is_us=True, content_hash="h", posted_at=utcnow(),
                apply_url="https://example.org/x", needs_scoring=True)
    base.update(kw)
    with session_scope() as s:
        j = Job(**base)
        s.add(j)
        s.flush()
        return j.id


def _process():
    ctx = AgentContext(agent=verification.NAME, allowed_tools=verification.ALLOWED_TOOLS)
    return ctx.call("verify.process", [])


def _get(jid) -> Job:
    with session_scope() as s:
        j = s.get(Job, jid)
        s.expunge(j)
        return j


def test_cross_source_duplicate_grouped_ats_primary():
    hn = _add(source="hn", external_id="hn-1", apply_url="https://boards.greenhouse.io/globex/jobs/77?gh_src=hn")
    gh = _add(source="greenhouse", external_id="77", apply_url="https://boards.greenhouse.io/globex/jobs/77")
    senior = _add(source="hn", external_id="hn-2", title="Senior SDET", apply_url="https://example.org/senior")
    c = _process()
    assert c["duplicates"] == 1
    a, b, s = _get(hn), _get(gh), _get(senior)
    assert a.dup_group == b.dup_group and b.is_primary and not a.is_primary
    assert s.is_primary and s.dup_group != a.dup_group


def test_primary_closing_promotes_next_listing():
    gh = _add(source="greenhouse", external_id="88", apply_url="https://boards.greenhouse.io/globex/jobs/88")
    hn = _add(source="hn", external_id="hn-3", apply_url="https://boards.greenhouse.io/globex/jobs/88")
    _process()
    assert _get(gh).is_primary and not _get(hn).is_primary
    with session_scope() as s:
        s.get(Job, gh).status = "closed"
    c = _process()
    assert c["promoted"] == 1
    h = _get(hn)
    assert h.is_primary and h.needs_scoring
    assert not _get(gh).is_primary


# ---------------------------------------------------------------- D-05 availability


def _ctx():
    return AgentContext(agent=verification.NAME, allowed_tools=verification.ALLOWED_TOOLS)


def test_link_checks_states():
    host = "https://avail-test.example"
    ids = {name: _add(source="hn", external_id=f"hn-{name}", title=f"SDET {name}", apply_url=f"{host}/{name}")
           for name in ("ok", "gone", "blocked", "err")}
    with respx.mock(assert_all_called=False) as m:
        m.get(f"{host}/robots.txt").mock(return_value=httpx.Response(404))
        m.get(f"{host}/ok").mock(return_value=httpx.Response(200, text="apply"))
        m.get(f"{host}/gone").mock(return_value=httpx.Response(404))
        m.get(f"{host}/blocked").mock(return_value=httpx.Response(403))
        m.get(f"{host}/err").mock(return_value=httpx.Response(500))
        c = _ctx().call("verify.check_links", 30)
    assert c == {"checked": 4, "link_live": 1, "link_blocked": 1, "dead": 1, "unchecked": 1}
    ok, gone, blocked, err = (_get(ids[k]) for k in ("ok", "gone", "blocked", "err"))
    assert ok.availability == "link_live" and ok.link_http_status == 200
    assert gone.availability == "dead" and gone.status == "closed"
    assert blocked.availability == "link_blocked" and blocked.status == "open" and blocked.verification_status != "verified"
    assert err.availability == "unchecked" and err.status == "open"
    # rechecked only after LINK_RECHECK_HOURS
    with respx.mock(assert_all_called=False):
        assert _ctx().call("verify.check_links", 30)["checked"] == 0


def test_robots_disallow_leaves_unchecked():
    host = "https://robots-test.example"
    jid = _add(source="hn", external_id="hn-r", apply_url=f"{host}/jobs/1")
    with respx.mock(assert_all_called=False) as m:
        m.get(f"{host}/robots.txt").mock(return_value=httpx.Response(200, text="User-agent: *\nDisallow: /jobs/"))
        page = m.get(f"{host}/jobs/1").mock(return_value=httpx.Response(200))
        _ctx().call("verify.check_links", 30)
    assert not page.called
    assert _get(jid).availability == "unchecked"


def test_verified_requires_live_availability():
    jid = _add(source="hn", external_id="hn-v", apply_url="https://nowhere.example/j")
    _process()
    j = _get(jid)
    assert j.availability == "unchecked" and j.verification_status == "needs_review"
    assert any("availability" in n for n in j.verification_notes)


def test_legacy_verified_without_availability_is_reverified():
    """A v0.1.0 row: verified under the old rules, availability never checked, nothing changed since."""
    jid = _add(source="hn", external_id="hn-legacy", needs_scoring=False, verification_status="verified",
               availability="unchecked")
    _process()
    assert _get(jid).verification_status == "needs_review"


def test_ats_job_in_latest_poll_is_live():
    with session_scope() as s:
        co = Company(name="Globex", normalized_name="globex", discovered_via="manual")
        s.add(co)
        s.flush()
        b = CareerBoard(company_id=co.id, ats="greenhouse", board_id="globex", discovered_by="manual",
                        last_success_at=utcnow())
        s.add(b)
        s.flush()
        bid = b.id
    jid = _add(source="greenhouse", external_id="99", board_id=bid, last_seen_at=utcnow(),
               apply_url="https://boards.greenhouse.io/globex/jobs/99")
    _process()
    j = _get(jid)
    assert j.availability == "live_ats" and j.verification_status == "verified"
    # not in the latest poll -> not live
    with session_scope() as s:
        s.get(Job, jid).last_seen_at = utcnow() - timedelta(days=2)
        s.get(Job, jid).needs_scoring = True
        s.get(Job, jid).availability = "unchecked"
    _process()
    assert _get(jid).verification_status == "needs_review"
