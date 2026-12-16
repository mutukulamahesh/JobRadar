"""ATS connectors against recorded-shape responses (respx mocks httpx; no network)."""

from __future__ import annotations

import httpx
import pytest
import respx

import radar.tools  # noqa: F401 - registers ats.* tools
from radar.runtime import AgentContext
from radar.tools.http import HttpError

GH = "https://boards-api.greenhouse.io/v1/boards"


def ctx():
    c = AgentContext(agent="career_monitoring", allowed_tools=["ats.*"])
    c.cfg["sources"]["career_monitoring"]["min_seconds_between_requests_per_host"] = 0
    return c


@respx.mock
def test_greenhouse_fetches_detail_only_for_relevant_titles():
    respx.get(f"{GH}/acme/jobs").mock(return_value=httpx.Response(200, json={"jobs": [
        {"id": 1, "title": "Senior SDET", "location": {"name": "Remote - US"}, "absolute_url": "https://example.com/1",
         "first_published": "2026-12-10T12:00:00-05:00"},
        {"id": 2, "title": "Account Executive", "location": {"name": "NYC"}},
    ]}))
    detail = respx.get(f"{GH}/acme/jobs/1").mock(return_value=httpx.Response(200, json={
        "content": "&lt;p&gt;Playwright, Python. Salary $150,000 - $180,000.&lt;/p&gt;",
        "metadata": [{"name": "Employment Type", "value": "Full-time"}]}))
    other = respx.get(f"{GH}/acme/jobs/2").mock(return_value=httpx.Response(200, json={}))
    c = ctx()
    jobs, total = c.call("ats.greenhouse.fetch_jobs", "acme")
    assert total == 2 and len(jobs) == 1
    j = jobs[0]
    assert j.title == "Senior SDET" and j.employment_type == "Full-time" and j.salary_min == 150000
    assert j.posted_at is not None and j.posted_at.tzinfo is None  # stored as naive UTC
    assert detail.called and not other.called


@respx.mock
def test_lever_maps_commitment_and_salary():
    respx.get("https://api.lever.co/v0/postings/acme?mode=json").mock(return_value=httpx.Response(200, json=[
        {"id": "abc", "text": "QA Architect", "categories": {"commitment": "Contract", "location": "Dallas, TX"},
         "descriptionPlain": "Selenium", "hostedUrl": "https://jobs.lever.co/acme/abc", "createdAt": 1765800000000,
         "salaryRange": {"min": 140000, "max": 170000, "interval": "per-year-salary"}},
    ]))
    jobs, total = ctx().call("ats.lever.fetch_jobs", "acme")
    assert total == 1 and jobs[0].employment_type == "Contract" and jobs[0].salary_max == 170000
    assert jobs[0].posted_at is not None


@respx.mock
def test_ashby_maps_compensation_summary():
    respx.get("https://api.ashbyhq.com/posting-api/job-board/acme?includeCompensation=true").mock(
        return_value=httpx.Response(200, json={"jobs": [
            {"id": "x1", "title": "AI Evaluation Engineer", "location": "Remote", "isRemote": True, "employmentType": "FullTime",
             "descriptionPlain": "LLM evals", "jobUrl": "https://jobs.ashbyhq.com/acme/x1", "publishedAt": "2026-12-12T00:00:00Z",
             "compensation": {"scrapeableCompensationSalarySummary": "$160K – $200K"}},
        ]}))
    jobs, _ = ctx().call("ats.ashby.fetch_jobs", "acme")
    assert jobs[0].title == "AI Evaluation Engineer" and jobs[0].workplace_hint == "remote"
    assert jobs[0].salary_min == 160000 and jobs[0].salary_max == 200000


@respx.mock
def test_missing_board_probe_returns_none_and_fetch_raises():
    respx.get(f"{GH}/ghost").mock(return_value=httpx.Response(404))
    respx.get(f"{GH}/ghost/jobs").mock(return_value=httpx.Response(404))
    c = ctx()
    assert c.call("ats.greenhouse.probe", "ghost") is None
    with pytest.raises(HttpError) as e:
        c.call("ats.greenhouse.fetch_jobs", "ghost")
    assert e.value.status == 404


@respx.mock
def test_rate_limit_is_respected_and_counted_as_retry():
    route = respx.get(f"{GH}/acme/jobs").mock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "0"}), httpx.Response(200, json={"jobs": []})])
    c = ctx()
    jobs, total = c.call("ats.greenhouse.fetch_jobs", "acme")
    assert total == 0 and route.call_count == 2 and c.retries == 1


@respx.mock
def test_user_agent_is_honest():
    route = respx.get(f"{GH}/acme/jobs").mock(return_value=httpx.Response(200, json={"jobs": []}))
    ctx().call("ats.greenhouse.fetch_jobs", "acme")
    assert route.calls[0].request.headers["User-Agent"].startswith("OpportunityRadar/")
