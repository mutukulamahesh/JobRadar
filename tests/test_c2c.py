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
    ("Contract position, 6 months, remote", "contract_unspecified", "unknown"),
    ("1099 contract, 3 months", "1099", "unknown"),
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
    r = score_job(_job("1099", "unknown"), None, cfg, {"total": 0.8})
    assert r["blocker"] and "1099" in r["blocker"] and r["total"] <= 20
    cfg2 = copy.deepcopy(cfg)
    cfg2["tracks"]["contract"]["allow_1099"] = True
    assert score_job(_job("1099", "unknown"), None, cfg2, {"total": 0.8})["blocker"] is None


def test_c2c_ranks_above_w2_contract_and_no_c2c_flagged():
    cfg = load_config()
    m = {"total": 0.8}
    c2c = score_job(_job("c2c", "confirmed"), None, cfg, m)
    w2 = score_job(_job("w2_contract", "unknown"), None, cfg, m)
    no = score_job(_job("w2_contract", "excluded", sponsorship_flags={"no_c2c": True}), None, cfg, m)
    assert c2c["total"] > w2["total"] >= no["total"]
    assert "no C2C" in no["components"]["arrangement"]["why"]
    assert c2c["blocker"] is None and no["blocker"] is None  # flagged, not hidden


# ---------------------------------------------------------------- D-19 negated / conditional / contradictory C2C


@pytest.mark.parametrize("text,want", [
    ("C2C not allowed. 6 month contract", "excluded"),
    ("We are not open to C2C for this role. Contract 12 months", "excluded"),
    ("Corp to corp is not accepted; W2 contract", "excluded"),
    ("No C2C, only W2. 6+ months. $50/hr", "excluded"),
    ("C2C candidates will not be considered", "excluded"),
    ("C2C: No | W2: Yes", "excluded"),
    ("Can't do C2C on this one", "excluded"),
    ("W2 only contract, 6 months", "excluded"),
    ("No third party candidates please", "excluded"),
    ("C2C through approved vendors only. 6 month contract", "conditional"),
    ("C2C is possible only via our preferred vendors", "conditional"),
    ("C2C ok for USC/GC only", "conditional"),
    ("Rate $70/hr on C2C", "confirmed"),
    ("C2C/W2/1099", "confirmed"),
    ("Corp-to-corp or W2. 6 month contract", "confirmed"),
    ("No H1B, C2C ok", "confirmed"),  # the negation belongs to H1B, not to C2C
    ("C2C is fine. Visa: no OPT", "confirmed"),
    ("C2C/W2 accepted. Note: No C2C for this client", "unknown"),  # contradictory
    ("C2C ok. W2 only", "unknown"),  # contradictory
    ("Contract position, 6 months, remote", "unknown"),  # not stated
])
def test_d19_c2c_phrasings(text, want):
    from radar.tools.text import analyze_c2c

    r = analyze_c2c(text)
    assert r.status == want, (text, r)
    if want in ("excluded", "confirmed", "conditional"):
        assert r.evidence  # the sentence that decided it is kept for display


def test_d19_contradictory_is_marked_and_keeps_both_quotes():
    from radar.tools.text import analyze_c2c

    r = analyze_c2c("C2C/W2 accepted. Note: No C2C for this client")
    assert r.contradictory and len(r.evidence) >= 2


def test_d19_negated_c2c_is_never_arrangement_c2c():
    for t in ["C2C not allowed. 6 month contract", "We are not open to C2C. Contract", "Corp to corp is not accepted"]:
        assert parse_requirement(t).arrangement != "c2c", t


def test_d19_evidence_and_condition_stored_on_job():
    from radar.tools.intel import build_job_fields

    f = build_job_fields(cfg=load_config(), source="email", external_id="x1", title="SDET (Contract)", company_name="Acme",
                         description="12 month contract. C2C through approved vendors only. Remote.")
    assert f["c2c_status"] == "conditional" and "approved vendors" in (f["c2c_condition"] or "")
    assert any("approved vendors" in e for e in f["c2c_evidence"])
    f = build_job_fields(cfg=load_config(), source="email", external_id="x2", title="SDET", company_name="Acme",
                         description="6 month contract. C2C not allowed. W2 only.")
    assert f["c2c_status"] == "excluded" and f["c2c_evidence"]


def test_d19_conditional_scores_below_confirmed_with_reason():
    cfg = load_config()
    m = {"total": 0.8}
    yes = score_job(_job("c2c", "confirmed"), None, cfg, m)
    cond = score_job(_job("c2c", "conditional", c2c_condition="approved vendors only"), None, cfg, m)
    unk = score_job(_job("contract_unspecified", "unknown"), None, cfg, m)
    assert yes["total"] > cond["total"] > unk["total"]
    assert "approved vendors only" in cond["components"]["arrangement"]["why"]
    assert "ask the recruiter" in unk["components"]["arrangement"]["why"]


def test_d19_negated_1099_not_treated_as_1099_and_1099_only_still_blocked():
    assert parse_requirement("No C2C/1099, W2 only. Contract").arrangement == "w2_contract"
    r = score_job(_job("1099", "unknown"), None, load_config(), {"total": 0.9})
    assert r["blocker"] and "1099" in r["blocker"]

@pytest.mark.parametrize("text,status", [
    ("Healthcare Claims Automation Tester- W2 contract role. Please share: Hourly rate on C2C/W2:", "unknown"),
    ("Submission details: Tax terms (W2/C2C):", "unknown"),
    ("Tax terms (W2/C2C): \nRate: $60/hr on C2C", "confirmed"),
    ("C2C: Yes", "confirmed"),
])
def test_c2c_form_field_label_is_not_evidence(text, status):
    from radar.tools.text import analyze_c2c
    assert analyze_c2c(text).status == status
