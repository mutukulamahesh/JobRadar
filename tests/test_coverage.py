"""C-01: source coverage numbers come from stored state and jobs, per source, with nothing invented."""

from __future__ import annotations

from datetime import timedelta

from radar.config import load_config
from radar.coverage import health, source_coverage
from radar.db import session_scope
from radar.models import AgentRun, CareerBoard, Company, Job, SourceState, utcnow


def _job(**kw):
    d = {"source": "email", "external_id": kw.pop("ext"), "company_name": "Acme", "title": "SDET", "content_hash": "h",
         "role_family": "sdet", "status": "open", "is_primary": True}
    d.update(kw)
    return Job(**d)


def test_coverage_rows_per_source():
    now = utcnow()
    with session_scope() as s:
        s.add(SourceState(key="gmail", last_run_at=now, last_success_at=now, consecutive_failures=0,
                          cursor={"backlog": 300, "last_listed": 500, "processed": []}))
        s.add(SourceState(key="hn_hiring", last_run_at=now, last_success_at=now - timedelta(days=5), consecutive_failures=2,
                          last_error="HTTPError: 503"))
        s.add(AgentRun(agent="email_discovery", status="success", started_at=now,
                       output_summary={"metrics": {"gmail": {"messages": 200, "listed": 500}, "outlook": {"skipped": "disabled"}}}))
        s.add_all([_job(ext="g1", message_ref="gmail:1", c2c_status="confirmed"),
                   _job(ext="g2", message_ref="gmail:2", c2c_status="conditional"),
                   _job(ext="g3", message_ref="gmail:3", is_primary=False),  # duplicate: counted once
                   _job(ext="g4", message_ref="gmail:4", role_family=None),  # not relevant
                   _job(ext="o1", message_ref="outlook:<a@b>"),
                   _job(ext="d1", message_ref=None),
                   _job(source="hn", ext="h1", first_seen_at=now - timedelta(days=30))])
        co = Company(name="Acme", normalized_name="acme", discovered_via="manual")
        s.add(co)
        s.flush()
        s.add(CareerBoard(company_id=co.id, ats="greenhouse", board_id="acme", discovered_by="manual", last_success_at=now))
        s.add(_job(source="greenhouse", ext="1", availability="open_confirmed"))
    rows = {r["key"]: r for r in source_coverage(load_config())}
    g = rows["gmail"]
    assert (g["messages_read_7d"], g["messages_listed"], g["backlog"]) == (200, 500, 300)
    assert (g["discovered_7d"], g["relevant_open"], g["c2c_confirmed"]) == (4, 2, 1)
    assert rows["outlook"]["relevant_open"] == 1 and rows["email_inbox"]["relevant_open"] == 1
    assert rows["hn_hiring"]["discovered_7d"] == 0 and rows["hn_hiring"]["relevant_open"] == 1
    assert health(rows["hn_hiring"] | {"enabled": True}) == "failing"
    assert health(g | {"enabled": True}) == "warning"  # backlog pending
    ats = rows["ats:greenhouse"]
    assert ats["relevant_open"] == 1 and ats["open_confirmed"] == 1 and health(ats) == "ok"
    assert rows["yc"]["last_success_at"] is None and rows["yc"]["relevant_open"] is None  # no jobs measure for yc


def test_coverage_on_empty_database_has_no_made_up_numbers():
    rows = source_coverage(load_config())
    for r in rows:
        assert r["last_success_at"] is None
        assert r.get("relevant_open") in (None, 0) and r.get("messages_read_7d") in (None, 0)
