"""R-03: C2C eligibility, 1099 exclusion, ranking of C2C over W-2 contract."""

from __future__ import annotations

import copy

import pytest

from radar.config import load_config
from radar.tools.scoring import score_job
from radar.tools.text import parse_requirement


@pytest.mark.parametrize("text,arr,c2c", [
    ("Contract role, 12 months, C2C ok, $70/hr", "c2c", "confirmed"),
    ("Corp-to-corp or W2. 6 month contract", "c2c", "confirmed"),
    ("No C2C, only W2. 6+ months. $50/hr", "w2_contract", "excluded"),
    ("W2 only contract, 6 months", "w2_contract", "excluded"),
    ("Contract position, 6 months, remote", "contract_unspecified", "unconfirmed"),
    ("1099 contract, 3 months", "1099", "unconfirmed"),
    ("C2C or 1099 accepted, 6 month contract", "c2c", "confirmed"),
    ("Full-time role with benefits", "fulltime", None),
])
def test_c2c_status(text, arr, c2c):
    r = parse_requirement(text)
    assert (r.arrangement, r.c2c_status) == (arr, c2c)


@pytest.mark.parametrize("text", ["Contract role. Job ID 1099. 6 months", "Contract, $1099 stipend", "Contract; req #1099"])
def test_1099_as_a_number_is_not_an_arrangement(text):
    assert parse_requirement(text).arrangement != "1099"


def _job(arr, c2c, **kw):
    return {"track": "contract", "arrangement": arr, "c2c_status": c2c, "workplace": "remote", "is_us": True,
            "rate_min": 75, "rate_max": 85, "role_relevance": 1.0, "sponsorship_flags": {}, **kw}


def test_1099_blocked_by_default_and_allowed_by_setting():
    cfg = load_config()
    r = score_job(_job("1099", "unconfirmed"), None, cfg, {"total": 0.8})
    assert r["blocker"] and "1099" in r["blocker"] and r["total"] <= 20
    cfg2 = copy.deepcopy(cfg)
    cfg2["tracks"]["contract"]["allow_1099"] = True
    assert score_job(_job("1099", "unconfirmed"), None, cfg2, {"total": 0.8})["blocker"] is None


def test_c2c_ranks_above_w2_contract_and_no_c2c_flagged():
    cfg = load_config()
    m = {"total": 0.8}
    c2c = score_job(_job("c2c", "confirmed"), None, cfg, m)
    w2 = score_job(_job("w2_contract", "unconfirmed"), None, cfg, m)
    no = score_job(_job("w2_contract", "excluded", sponsorship_flags={"no_c2c": True}), None, cfg, m)
    assert c2c["total"] > w2["total"] >= no["total"]
    assert "no C2C" in no["components"]["arrangement"]["why"]
    assert c2c["blocker"] is None and no["blocker"] is None  # flagged, not hidden
