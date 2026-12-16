"""Career Monitoring Agent: (A) find official ATS boards for known companies, (B) poll due boards.

Decisions it makes each run: which companies to investigate (priority + budget), which boards are
due, when to back off a failing board, and when a missing job is really closed (2 consecutive misses).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed

from radar.connectors.base import load_all
from radar.runtime import AgentContext, AgentResult
from radar.tools.intel import build_job_fields

NAME = "career_monitoring"
PURPOSE = "Discover official career boards and monitor them for new, changed and removed jobs"
ALLOWED_TOOLS = ["careers.*", "ats.*", "kb.companies_needing_careers", "kb.set_career_status", "kb.upsert_board",
                 "kb.boards_due", "kb.record_board_poll", "kb.upsert_job", "kb.mark_missing_jobs",
                 "kb.count_boards_due", "kb.count_companies_pending_careers"]


def _discover_one(ctx: AgentContext, comp: dict, interval: int) -> dict:
    conns = load_all()
    found: list[dict] = []
    note = None
    if comp.get("website"):
        res = ctx.call("careers.scan_website", comp["website"])
        note = res.get("note")
        for ats, bid in res["boards"][:3]:
            found.append({"ats": ats, "board_id": bid, "confidence": 0.95, "validation_status": "auto_ok",
                          "note": "linked from company website", "by": "website_link"})
    if not found:
        for b in ctx.call("careers.probe_slugs", comp["name"], comp.get("domain")):
            found.append({**b, "by": "slug_probe"})
    created = 0
    for b in found:
        r = ctx.call("kb.upsert_board", company_id=comp["id"], ats=b["ats"], board_id=b["board_id"],
                     careers_url=conns[b["ats"]].careers_url(b["board_id"]), discovered_by=b["by"],
                     confidence=b["confidence"], validation_status=b["validation_status"],
                     validation_note=b.get("note"), interval_minutes=interval)
        created += bool(r.get("created"))
    ctx.call("kb.set_career_status", comp["id"], "found" if found else "not_found")
    return {"boards": created, "note": note}


def _poll_one(ctx: AgentContext, board: dict) -> dict:
    try:
        jobs, total = ctx.call(f"ats.{board['ats']}.fetch_jobs", board["board_id"])
    except Exception as exc:  # noqa: BLE001 - recorded on the board, run continues
        ctx.call("kb.record_board_poll", board["pk"], success=False, error=f"{type(exc).__name__}: {exc}")
        return {"error": f"{board['ats']}/{board['board_id']}: {exc}"[:300]}
    new, changed = 0, []
    for rj in jobs:
        fields = build_job_fields(
            cfg=ctx.cfg, source=board["ats"], external_id=rj.external_id, title=rj.title,
            company_name=board["company_name"], description=rj.description_text or "", location=rj.location,
            employment_type=rj.employment_type, workplace_hint=rj.workplace_hint, apply_url=rj.apply_url,
            posted_at=rj.posted_at, posted_at_source="ats_field", salary_min=rj.salary_min, salary_max=rj.salary_max,
            comp_text=rj.comp_text, company_id=board["company_id"], board_pk=board["pk"])
        r = ctx.call("kb.upsert_job", fields)
        new += r["change"] == "new"
        if r["change"] != "unchanged":
            changed.append(r["job_id"])
    closed = ctx.call("kb.mark_missing_jobs", board["pk"], [j.external_id for j in jobs], board["ats"])
    ctx.call("kb.record_board_poll", board["pk"], success=True, total=total, relevant=len(jobs))
    return {"new": new, "changed": changed, "closed": closed, "relevant": len(jobs), "total": total}


def run(ctx: AgentContext, state: dict) -> AgentResult:
    cm = ctx.cfg["sources"]["career_monitoring"]
    workers = int(cm.get("max_concurrency", 6))
    interval = int(cm.get("board_interval_minutes", 30))
    errors: list[str] = []

    # (A) career discovery for companies without a known board, highest priority first
    to_discover = ctx.call("kb.companies_needing_careers", int(cm.get("discovery_budget_per_run", 40)))
    boards_found = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_discover_one, ctx, c, interval): c for c in to_discover}
        for f in as_completed(futs):
            try:
                boards_found += f.result()["boards"]
            except Exception as exc:  # noqa: BLE001
                c = futs[f]
                errors.append(f"discover {c['name']}: {exc}"[:300])
                ctx.call("kb.set_career_status", c["id"], "error")

    # (B) poll boards that are due
    due = ctx.call("kb.boards_due", int(cm.get("poll_budget_per_run", 200)))
    new = closed = relevant = 0
    changed: list[int] = []
    poll_errors = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for f in as_completed([ex.submit(_poll_one, ctx, b) for b in due]):
            r = f.result()
            if "error" in r:
                poll_errors += 1
                errors.append(r["error"])
                continue
            new += r["new"]
            closed += r["closed"]
            relevant += r["relevant"]
            changed += r["changed"]
    if not to_discover and not due:
        return AgentResult(agent=NAME, status="skipped", summary="no boards due and no companies awaiting career discovery")
    status = "success" if not errors else ("partial" if (due and poll_errors < len(due)) or boards_found else "failed")
    return AgentResult(
        agent=NAME, status=status,
        summary=f"career discovery: {len(to_discover)} companies -> {boards_found} new boards; "
                f"polled {len(due)} boards: {new} new, {len(changed)} changed, {closed} closed jobs",
        jobs_discovered=new, jobs_changed=len(changed), changed_job_ids=changed,
        metrics={"companies_checked": len(to_discover), "boards_found": boards_found, "boards_polled": len(due),
                 "poll_errors": poll_errors, "relevant_open_seen": relevant, "closed": closed,
                 "pending_discovery": ctx.call("kb.count_companies_pending_careers")},
        errors=errors[:20])
