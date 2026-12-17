"""Every dashboard page renders without exceptions against a seeded database (Streamlit AppTest)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from radar.db import session_scope
from radar.models import Company, GovFile, Job, MergeCandidate, utcnow

APP = Path(__file__).resolve().parent.parent / "app"
PAGES = ["Home.py", *sorted(p.relative_to(APP).as_posix() for p in (APP / "pages").glob("*.py"))]


@pytest.fixture
def seeded():
    if str(APP) not in sys.path:
        sys.path.insert(0, str(APP))
    with session_scope() as s:
        a = Company(name="Globex", normalized_name="globex", discovered_via="manual", hq_state="TX")
        b = Company(name="GLOBEX LLC", normalized_name="globex", discovered_via="gov", hq_state="TX")
        s.add_all([a, b])
        s.flush()
        s.add(MergeCandidate(company_a=a.id, company_b=b.id, score=100.0, evidence={"reason": "same normalized name only"}))
        common = dict(company_id=a.id, company_name="Globex", role_family="qa", role_relevance=1.0, workplace="remote",
                      location="Remote", is_us=True, content_hash="h", posted_at=utcnow(), score=80.0, match_score=0.7)
        s.add(Job(source="email", external_id="e1", title="SDET", track="contract", arrangement="c2c", c2c_status="confirmed",
                  message_ref="gmail:abc", source_url="https://mail.google.com/mail/u/0/#all/abc", match_basis="template",
                  **common))
        s.add(Job(source="greenhouse", external_id="g1", title="Senior SDET", track="fulltime", arrangement="fulltime",
                  availability="open_confirmed", match_basis="resume", apply_url="https://boards.greenhouse.io/globex/jobs/1", **common))
        s.add(GovFile(path="data/gov/inbox/LCA_Disclosure_Data_FY2026_Q1.xlsx", sha256="x" * 64, kind="LCA", fiscal_year=2026,
                      rows=10, status="failed", stage="validating", rows_accepted=0,
                      rejected={"missing visa class": 10}, validation={"usable rows": {"ok": False, "detail": "0 of 10"}},
                      error="validation failed: usable rows", attempts=3))
    yield


def _ids():
    with session_scope() as s:
        return s.query(GovFile).one().id, s.query(MergeCandidate).one().id


def test_gov_retry_button_queues_reimport(seeded):
    from streamlit.testing.v1 import AppTest

    gid, _ = _ids()
    at = AppTest.from_file(str(APP / "pages/9_Settings.py"), default_timeout=60).run()
    assert any("required files missing" in m.value for m in at.markdown)
    at.button(key=f"gov_retry_{gid}").click().run()
    assert not at.exception
    with session_scope() as s:
        assert s.get(GovFile, gid).retry_requested is True


def test_identity_review_keep_separate(seeded):
    from streamlit.testing.v1 import AppTest

    from radar.models import CompanyMergeLog

    _, mid = _ids()
    at = AppTest.from_file(str(APP / "pages/5_Company_Watchlist.py"), default_timeout=60).run()
    at.button(key=f"mc_sep_{mid}").click().run()
    assert not at.exception
    with session_scope() as s:
        assert s.get(MergeCandidate, mid).status == "separate"
        assert s.query(CompanyMergeLog).one().decision == "separate"


def test_identity_review_merge(seeded):
    from streamlit.testing.v1 import AppTest

    _, mid = _ids()
    at = AppTest.from_file(str(APP / "pages/5_Company_Watchlist.py"), default_timeout=60).run()
    at.button(key=f"mc_merge_{mid}").click().run()
    assert not at.exception
    with session_scope() as s:
        assert s.query(Company).count() == 1
        assert s.query(MergeCandidate).count() == 0


@pytest.mark.parametrize("page", PAGES)
def test_page_renders(seeded, page):
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(APP / page), default_timeout=60).run()
    assert not at.exception, [e.value for e in at.exception]
