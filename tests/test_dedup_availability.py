"""D-03/D-16 (deduplication), D-05/D-17 (availability) and D-18 (link security) regression tests."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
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


# ---------------------------------------------------------------- D-16 transitive duplicates


def test_d16_generic_recruiter_email_never_chains_two_ats_openings():
    """Two openings on one ATS board + one generic recruiter email that matches both by title."""
    a = _add(source="greenhouse", external_id="501", board_id=None, apply_url="https://boards.greenhouse.io/globex/jobs/501",
             description_text="Requisition ID: R-501. Own the Playwright framework for payments.")
    b = _add(source="greenhouse", external_id="502", board_id=None, apply_url="https://boards.greenhouse.io/globex/jobs/502",
             description_text="Requisition ID: R-502. Own API test automation for lending.")
    e = _add(source="email", external_id="em-1", apply_url=None, description_text="Need SDET, remote, C2C. Send resume.")
    c = _process()
    ja, jb, je = _get(a), _get(b), _get(e)
    assert ja.dup_group != jb.dup_group and ja.is_primary and jb.is_primary  # two openings stay two
    assert je.is_primary and je.dup_group not in (ja.dup_group, jb.dup_group)  # not hidden
    assert sorted(je.dup_candidates) == sorted([a, b]) and c["possible_duplicates"] == 1


def test_d16_group_constraint_holds_through_a_strong_link():
    """An email that strongly matches opening A (same link) must not pull opening B in through a weak match."""
    a = _add(source="greenhouse", external_id="601", apply_url="https://boards.greenhouse.io/globex/jobs/601")
    b = _add(source="greenhouse", external_id="602", apply_url="https://boards.greenhouse.io/globex/jobs/602")
    e = _add(source="email", external_id="em-2", apply_url="https://boards.greenhouse.io/globex/jobs/601?gh_src=mail")
    _process()
    ja, jb, je = _get(a), _get(b), _get(e)
    assert je.dup_group == ja.dup_group and not je.is_primary
    assert jb.dup_group != ja.dup_group and jb.is_primary


def test_d16_unambiguous_cross_source_duplicate_still_grouped():
    a = _add(source="greenhouse", external_id="701", apply_url="https://boards.greenhouse.io/globex/jobs/701")
    e = _add(source="email", external_id="em-3", apply_url=None)
    _process()
    assert _get(e).dup_group == _get(a).dup_group and not _get(e).is_primary


def test_d16_group_listings_unit():
    from radar.agents.verification import group_listings

    class J:
        def __init__(self, i):
            self.id = i

    inputs = {1: J_input("SDET", board_id=3, external_id="1"), 2: J_input("SDET", board_id=3, external_id="2"),
              3: J_input("SDET", source="email", external_id="x"), 4: J_input("SDET", source="email", external_id="y")}
    roots, amb = group_listings([J(i) for i in inputs], inputs)
    assert roots[1] != roots[2]
    assert set(amb) == {3, 4}  # each generic email could be either opening: kept visible, labelled
    assert all({roots[1], roots[2]} <= c for c in amb.values())


def J_input(title, **kw):
    return {"company": "Globex", "title": title, "location": "Remote", "source": kw.get("source", "greenhouse"),
            "external_id": kw.get("external_id"), "board_id": kw.get("board_id"), "apply_url": kw.get("apply_url"),
            "description": kw.get("description")}


# ---------------------------------------------------------------- D-17 availability (HTTP 200 is not "open")


def _ctx():
    return AgentContext(agent=verification.NAME, allowed_tools=verification.ALLOWED_TOOLS)


def public(url):  # test resolver: the example hosts are treated as public, everything else uses the real rules
    from radar.tools.urls import unsafe_reason

    return unsafe_reason(url, resolve=False)


OPEN_PAGE = "<html><h1>SDET open</h1><p>Build Playwright tests.</p><button>Apply now</button></html>"
CLOSED_PAGE = "<html><h1>SDET closed</h1><p>This position has been filled. Thank you for your interest.</p></html>"
PLAIN_PAGE = "<html><div id='app'></div><script src='/bundle.js'></script></html>"
EXPIRED_LD = ('<html><script type="application/ld+json">{"@type": "JobPosting", "title": "SDET expired", '
              '"validThrough": "2026-01-31T00:00:00Z"}</script><h1>SDET expired</h1><a>Apply</a></html>')


def test_d17_page_states():
    host = "https://avail-test.example"
    names = ("open", "closed", "plain", "expired", "gone", "blocked", "err", "redirected")
    ids = {n: _add(source="hn", external_id=f"hn-{n}", title=f"SDET {n}", apply_url=f"{host}/jobs/{1000 + i}")
           for i, n in enumerate(names)}
    with respx.mock(assert_all_called=False) as m:
        m.get(f"{host}/robots.txt").mock(return_value=httpx.Response(404))
        pages = {"open": httpx.Response(200, text=OPEN_PAGE, headers={"content-type": "text/html"}),
                 "closed": httpx.Response(200, text=CLOSED_PAGE, headers={"content-type": "text/html"}),
                 "plain": httpx.Response(200, text=PLAIN_PAGE, headers={"content-type": "text/html"}),
                 "expired": httpx.Response(200, text=EXPIRED_LD, headers={"content-type": "text/html"}),
                 "gone": httpx.Response(404), "blocked": httpx.Response(403), "err": httpx.Response(500),
                 "redirected": httpx.Response(302, headers={"location": "/careers"})}
        for i, n in enumerate(names):
            m.get(f"{host}/jobs/{1000 + i}").mock(return_value=pages[n])
        m.get(f"{host}/careers").mock(return_value=httpx.Response(200, text="<h1>Careers</h1><p>Join us</p>"))
        c = _ctx().call("verify.check_links", 30, public)
    got = {n: _get(ids[n]) for n in names}
    assert got["open"].availability == "open_confirmed"
    assert got["plain"].availability == "link_accessible"  # 200 alone is not open
    for n in ("closed", "expired", "gone", "redirected"):
        assert got[n].availability == "closed" and got[n].status == "closed", (n, got[n].availability_note)
    assert "filled" in got["closed"].availability_note and "generic careers page" in got["redirected"].availability_note
    assert got["blocked"].availability == "unknown" and got["blocked"].status == "open"
    assert got["err"].availability == "unknown" and got["err"].status == "open"
    assert c["open_confirmed"] == 1 and c["link_accessible"] == 1 and c["closed"] == 4 and c["unknown"] == 2
    # verified only when confirmed open
    assert got["plain"].verification_status == "needs_review"
    with respx.mock(assert_all_called=False):  # rechecked only after LINK_RECHECK_HOURS
        assert _ctx().call("verify.check_links", 30, public)["checked"] == 0


def test_d17_stale_ats_evidence_is_unknown():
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
    assert j.availability == "open_confirmed" and j.verification_status == "verified"
    with session_scope() as s:  # the board has not been polled successfully for 3 days
        s.get(CareerBoard, bid).last_success_at = utcnow() - timedelta(days=3)
        s.get(Job, jid).last_seen_at = utcnow() - timedelta(days=3)
    _process()  # no content change: re-evaluated anyway because ATS evidence ages
    j = _get(jid)
    assert j.availability == "unknown" and "stale" in j.availability_note and j.verification_status == "needs_review"


def test_verified_requires_confirmed_open():
    jid = _add(source="hn", external_id="hn-v", apply_url="https://nowhere.example/jobs/1")
    _process()
    j = _get(jid)
    assert j.availability == "unknown" and j.verification_status == "needs_review"
    assert any("availability" in n for n in j.verification_notes)


def test_legacy_verified_without_availability_is_reverified():
    """A v0.1.0 row: verified under the old rules, availability never checked, nothing changed since."""
    jid = _add(source="hn", external_id="hn-legacy", needs_scoring=False, verification_status="verified",
               availability="unknown")
    _process()
    assert _get(jid).verification_status == "needs_review"


def test_robots_disallow_leaves_unknown():
    host = "https://robots-test.example"
    jid = _add(source="hn", external_id="hn-r", apply_url=f"{host}/jobs/1")
    with respx.mock(assert_all_called=False) as m:
        m.get(f"{host}/robots.txt").mock(return_value=httpx.Response(200, text="User-agent: *\nDisallow: /jobs/"))
        page = m.get(f"{host}/jobs/1").mock(return_value=httpx.Response(200))
        _ctx().call("verify.check_links", 30, public)
    assert not page.called
    j = _get(jid)
    assert j.availability == "unknown" and "robots" in j.availability_note


# ---------------------------------------------------------------- D-18 link security


@pytest.mark.parametrize("url", [
    "http://localhost/jobs/1", "http://127.0.0.1/jobs/1", "http://10.0.0.5/careers/1", "http://192.168.1.10/jobs/1",
    "http://169.254.169.254/latest/meta-data", "http://[::1]/jobs/1", "http://[::ffff:127.0.0.1]/jobs/1",
    "http://printer.local/jobs/1", "http://intranet/jobs/1", "http://2130706433/jobs/1", "http://0x7f.0.0.1/jobs/1",
    "https://user:pass@jobs.example.com/jobs/1", "https://jobs.example.com:8443/jobs/1", "ftp://jobs.example.com/x",
    "file:///etc/passwd",
])
def test_d18_unsafe_destinations_refused(url):
    from radar.tools.urls import unsafe_reason

    assert unsafe_reason(url, resolve=False) is not None


def test_d18_dns_resolving_to_private_is_refused(monkeypatch):
    import socket

    from radar.tools.urls import unsafe_reason

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.1.2.3", 443))])
    assert "non-public" in unsafe_reason("https://jobs.attacker.example/jobs/1")


def test_d18_redirect_into_private_network_is_not_followed():
    host = "https://redir-test.example"
    jid = _add(source="email", external_id="em-r", apply_url=f"{host}/jobs/77")
    with respx.mock(assert_all_called=False) as m:
        m.get(f"{host}/robots.txt").mock(return_value=httpx.Response(404))
        m.get(f"{host}/jobs/77").mock(return_value=httpx.Response(302, headers={"location": "http://169.254.169.254/latest"}))
        internal = m.get("http://169.254.169.254/latest").mock(return_value=httpx.Response(200, text="secret"))
        _ctx().call("verify.check_links", 30, public)
    assert not internal.called
    j = _get(jid)
    assert j.availability == "unknown" and "unsafe destination" in j.availability_note and j.status == "open"


@pytest.mark.parametrize("url,ok", [
    ("https://boards.greenhouse.io/acme/jobs/123", True),
    ("https://jobs.lever.co/acme/abcd-1234", True),
    ("https://acme.wd5.myworkdayjobs.com/en-US/External/job/Dallas/SDET_R-1", True),
    ("https://www.indeed.com/viewjob?jk=abc", True),
    ("https://www.linkedin.com/jobs/view/123456789", True),
    ("https://acme.example.com/careers/sdet-123", True),
    ("https://acme.example.com/accounting-jobs/positions/42", True),
    ("https://www.indeed.com/unsubscribe?id=1", False),
    ("https://vendor.example.com/email-preferences", False),
    ("https://click.vendor.example.com/track/abc", False),
    ("https://accounts.google.com/signin/v2", False),
    ("https://www.linkedin.com/in/some-recruiter", False),
    ("https://calendly.com/recruiter/15min", False),
    ("https://acme.example.com/", False),
    ("https://acme.example.com/about", False),
    ("mailto:rec@vendor.example.com", False),
])
def test_d18_only_application_links_are_checked(url, ok):
    from radar.tools.urls import is_application_url

    assert is_application_url(url) is ok


def test_d18_non_application_link_is_never_fetched():
    jid = _add(source="email", external_id="em-u", apply_url="https://vendor.example.com/unsubscribe?u=1")
    with respx.mock(assert_all_called=False) as m:
        route = m.get(url__regex=r".*").mock(return_value=httpx.Response(200))
        c = _ctx().call("verify.check_links", 30, public)
    assert not route.called and c["not_fetched"] == 1
    assert _get(jid).availability == "unknown"


@pytest.mark.parametrize("url,canonical", [
    ("https://www.indeed.com/rc/clk?jk=ABC123&from=jobalert&tk=9", "https://www.indeed.com/viewjob?jk=abc123"),
    ("https://www.linkedin.com/comm/jobs/view/4455667788?trackingId=x&refId=y", "https://www.linkedin.com/jobs/view/4455667788"),
    ("https://boards.greenhouse.io/acme/jobs/123?gh_src=abc&utm_source=mail", "https://boards.greenhouse.io/acme/jobs/123"),
    ("https://careers.acme.example.com/job?req=R-77&utm_campaign=x", "https://careers.acme.example.com/job?req=R-77"),
    ("https://jobs.example.com/apply?position=42&utm_medium=email", "https://jobs.example.com/apply?position=42"),  # unknown kept
])
def test_d14_canonical_urls_keep_identity(url, canonical):
    from radar.tools.urls import canonical_job_url

    assert canonical_job_url(url) == canonical


def test_d17_discussion_post_never_confirms_an_opening():
    """An HN 'Who is hiring' comment staying up (with 'apply' in it) is not evidence the job is open,
    and a reply saying 'we filled ours' must not close it either."""
    from radar.agents.verification import assess_page

    hn = "https://news.ycombinator.com/item?id=42"
    page = "<p>Acme | SDET | Remote. Apply at acme.example.com/jobs</p><p>reply: this position has been filled?</p>"
    assert assess_page(200, page, title="SDET", original_url=hn, final_url=hn)[0] == "link_accessible"