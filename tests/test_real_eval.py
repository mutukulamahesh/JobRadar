"""E-01: redaction of real postings, stratified sampling, and the human-label suite."""

from __future__ import annotations

import json

from evals import real_sample as R
from evals.run import RealLabelled
from radar.config import load_config
from radar.db import session_scope
from radar.models import Job

RAW = """Role: SDET (Playwright)
Contract 12 months, C2C ok, $70/hr. Remote US.
Apply: https://jobs.vendor.example.com/apply?id=9&email=priya.sharma@vendorco.example.com
Call me at (214) 555-0101 or +1 972.555.0199 ext 12, or write to priya.sharma@vendorco.example.com.
Priya will set up the call.

Thanks,
Priya Sharma
Senior Recruiter | VendorCo
4500 Main St, Dallas TX"""


def test_redaction_removes_contact_data_and_signature():
    t = R.redact(RAW, ["Priya Sharma"])
    for leak in ("priya", "Priya", "555-0101", "555.0199", "Main St", "id=9", "@vendorco"):
        assert leak not in t, leak
    assert "[link: jobs.vendor.example.com]" in t and "[phone]" in t and "[email]" in t
    assert "C2C ok, $70/hr" in t and "[signature removed]" in t  # the job content itself is kept


def test_redaction_of_obfuscated_addresses_keeps_ordinary_text():
    t = R.redact("Email jane (at) acme (dot) com or bob [at] acme.io or eve.x at acme.com. Work at Acme. We are at the forefront.")
    assert "jane" not in t and "bob" not in t and "eve" not in t and t.count("[email]") == 3
    assert "Work at Acme" in t and "at the forefront" in t


def _add(source, track, ext, text):
    with session_scope() as s:
        s.add(Job(source=source, external_id=ext, company_name="Acme", title="SDET", track=track, content_hash="h",
                  description_text=text, contact_name="Priya Sharma"))


def test_sample_is_stratified_and_blind():
    for i in range(6):
        _add("email", "contract", f"e{i}", RAW)
        _add("greenhouse", "fulltime", f"g{i}", "Full-time SDET. We sponsor H-1B transfers.")
    _add("hn", "fulltime", "h1", "SDET | Remote | Full-time")
    rows = R.sample(6)
    assert {r["source"] for r in rows} == {"email", "ats", "hn"}
    for r in rows:
        assert set(r) == {"id", "source", "title", "company", "location", "text"}  # no predictions, scores, statuses
        assert "Priya" not in r["text"] and "@" not in r["text"]


def test_real_labelled_suite_not_judged_without_enough_labels():
    s = RealLabelled()
    m, _ = s.run(load_config())
    passed, misses = s.judge(m)
    assert m["labelled"] == 0 and passed and "not judged" in misses[0]


def test_real_labelled_suite_scores_against_human_labels():
    R.OUT_DIR.mkdir(parents=True, exist_ok=True)
    posts = [{"id": f"r-{i}", "source": "email", "title": "SDET (Contract)", "company": "Acme", "location": "Remote, US",
              "text": "12 month contract. C2C not allowed. W2 only. Remote US."} for i in range(RealLabelled.MIN_LABELS)]
    (R.DATA_DIR / "evals" / "real_postings.jsonl").write_text("".join(json.dumps(p) + "\n" for p in posts), encoding="utf-8")
    for p in posts:
        R.save_label({"id": p["id"], "role_relevant": "yes", "track": "contract", "arrangement": "w2_contract",
                      "c2c_status": "excluded", "sponsorship_status": "unsure", "workplace": "remote", "is_us": "yes",
                      "labeller": "t", "by": "human"})
    s = RealLabelled()
    m, fails = s.run(load_config())
    assert m["labelled"] == RealLabelled.MIN_LABELS and "sponsorship_status" not in m["support"]  # unsure skipped
    assert m["fields"]["c2c_status"] == 1.0 and m["fields"]["track"] == 1.0, fails[:3]
    assert s.judge(m)[0]
    (R.DATA_DIR / "evals" / "real_postings.jsonl").unlink()
    (R.DATA_DIR / "evals" / "real_labels.jsonl").unlink()
