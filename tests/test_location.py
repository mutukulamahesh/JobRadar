"""D-01 regression tests: US-eligibility of real stored records that were mis-resolved (live run 2026-12-16).

is_us semantics: True = a US place or US-remote; False = only non-US places; None = unknown
(bare "Remote", worldwide, ambiguous city). Unknown must never be reported as US.
"""

import pytest

from radar.tools.geo import resolve
from radar.tools.sources import hn_header_fields
from radar.tools.text import parse_location

# (stored location string, expected is_us): job ids from the live KB in comments
LOCATIONS = [
    ("Taipei", False),  # job 95 (ashby): was None
    ("Utrecht, Hybrid (NL)", False),  # job 16: was None
    ("REMOTE (AMER or EMEA time zones)", None),  # job 2: was False (blocked); time zones are not eligibility (D-08)
    ("REMOTE (EEA)", False),  # job 46: was None
    ("SF, ONSITE", True),  # job 8: was None
    ("Bielefeld", False),
    ("Yerevan, Armenia", False),
    ("Toulouse, France", False),
    ("Munich, Germany", False),
    ("Hybrid (London, UK)", False),
    ("Remote (U.S. Eastern/Central Time)", None),  # working hours only (D-08)
    ("Chicago IL or Remote (US, Brazil or EU)", True),
    ("REMOTE (US, Budapest)", True),
    ("REMOTE (worldwide)", None),  # worldwide remote: unknown, not blocked and not confirmed US
    ("REMOTE (worldwide, any timezone)", None),
    ("100% Remote (Global)", None),
    ("REMOTE(World) / Brno, Czech Republic", None),  # "Republic" must not resolve to Republic, MO
    ("Remote", None),
    ("", None),
    # ambiguity and qualifiers
    ("Cambridge", None),
    ("Vancouver, BC", False),
    ("Vancouver, WA", True),
    ("Paris", False),
    ("Plano, TX", True),
    ("Lehi, UT", True),
    ("Toronto, ON, Canada", False),
    # D-08 (PR #1 review): working hours / time zones are not eligibility; restrictions and exclusions win
    ("India (Remote, US hours)", False),
    ("Canada only - remote EST", False),
    ("Remote, US excluded", False),
    ("Remote Canada (US Eastern hours)", False),
    ("Bengaluru, India - Remote EST", False),
    ("Remote (EST hours)", None),
    ("Remote (CET / UTC+1)", None),
    ("Remote, US time zones", None),
    ("Remote - outside the US", False),
    ("Remote (non-US)", False),
    ("Remote (US only)", True),
    ("US only, EST hours", True),
    ("Remote, must be based in Canada", False),
    ("Dallas, TX (CST)", True),
    ("Remote (US, Canada)", True),
    ("Full-time only, Remote", None),
    ("No visa sponsorship, US citizens", True),
]


@pytest.mark.parametrize("loc,expected", LOCATIONS)
def test_location_us_eligibility(loc, expected):
    assert parse_location(loc).is_us is expected


def test_unknown_is_distinct_from_us():
    r = resolve("Remote")
    assert r.is_us is None and not r.countries
    assert resolve("Cambridge").ambiguous == ["Cambridge"]


# Real HN "Who is hiring" headers -> (company, location, is_us)
HN_HEADERS = [
    ("*Thinkwell Is Hiring: AI Engineers, Full-Stack Developers & Business Development Specialists | Remote (US)*",
     "Thinkwell", "Remote (US)", True),  # job 3: location was None
    ("Sustaind | LegalTech | Bielefeld | Remote", "Sustaind", "Bielefeld", False),  # job 10
    ("ZYAKU LLC | Yerevan, Armenia | ONSITE | Full-time | https://zyaku.com/armenia/careers",
     "ZYAKU LLC", "Yerevan, Armenia", False),  # job 24
    ("aboutGolf | Senior Software & Systems Engineer | Full-time | [Location / Remote Policy] | https://www.aboutgolf.com",
     "aboutGolf", None, None),  # job 28: template placeholder is not a location
    ("MixRank (YC S11) | Software Engineers | 100% Remote (Global) | Full-Time MixRank processes petabytes of data "
     "every month through web crawling. Hundreds of customers use our data products",
     "MixRank", "100% Remote (Global)", None),  # job 32: paragraph was stored as location
    ("GovStar | https://govstar.us | Remote (U.S. Eastern/Central Time) | Security Engineer + Data Engineer | U.S. Citizens",
     "GovStar", "Remote (U.S. Eastern/Central Time)", None),  # job 41: URL was stored in location
    ("Curiosity ( https://curiosity.ai ) | Forward Deployed Engineer, DevOps Architect | Toulouse, France | ONSITE | "
     "Full-time (CDI) | Visa support", "Curiosity", "Toulouse, France", False),  # job 37: location was 'ONSITE'
    ("Proxima Fusion | Senior Software Engineer (Dev Platform) | Munich, Germany | ONSITE | Full-time",
     "Proxima Fusion", "Munich, Germany", False),  # job 45
    ("Quaisr | Hybrid (London, UK) | Full time", "Quaisr", "Hybrid (London, UK)", False),  # job 54: location was None
    ("Quantum Rise | Chicago IL or Remote (US, Brazil or EU) | Full-time | No visa sponsorship | https://www.quantumrise.com/",
     "Quantum Rise", "Chicago IL or Remote (US, Brazil or EU)", True),  # job 40
    ("Opsfleet | AI Engineer (Agentic / GenAI) | REMOTE (EEA) | Full-time", "Opsfleet", "REMOTE (EEA)", False),  # job 46
]


@pytest.mark.parametrize("header,company,location,is_us", HN_HEADERS)
def test_hn_header_location(header, company, location, is_us):
    f = hn_header_fields(header)
    assert f["company"] == company
    assert f["location"] == location
    assert parse_location(f["location"]).is_us is is_us
    assert "http" not in (f["location"] or "")


def test_hn_title_not_taken_from_location():
    f = hn_header_fields("*Thinkwell Is Hiring: AI Engineers, Full-Stack Developers | Remote (US)*")
    assert f["title"].startswith("AI Engineers")
    assert f["location"] == "Remote (US)"
