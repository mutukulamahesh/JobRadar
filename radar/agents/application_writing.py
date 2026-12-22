"""Application Writing Agent (Phase 3): drafts short recruiter replies for QA jobs that are ready.

Mode (config `application.mode`): manual = no drafts are generated; approval = drafts wait for your approval
in the Application Center (human-in-the-loop LangGraph interrupt, radar/outreach.py). 'auto' (sending) is not
available: the radar never sends email. Pause it with `application.paused` or the agent pause control.

Gates are deterministic and re-checked when each draft is created (exclusions, eligibility, one application
per requirement, active resume with an 'auto' recommendation, a header-verified recipient).
"""

from __future__ import annotations

from sqlalchemy import select

from radar.db import session_scope
from radar.models import Application, ApplicationEvent, Job
from radar.runtime import AgentContext, AgentResult, tool

NAME = "application_writing"
PURPOSE = "Draft short recruiter replies for ready QA jobs (approval mode; nothing is sent)"
ALLOWED_TOOLS = ["apply.*"]
DRAFTABLE = {"ready_to_apply", "needs_clarification"}


def mode_of(cfg: dict) -> tuple[str, str | None]:
    a = cfg.get("application") or {}
    mode = (a.get("mode") or "approval").lower()
    if mode == "auto":
        return "approval", "mode 'auto' is not available; treated as approval (drafts wait for you)"
    if mode not in ("manual", "approval"):
        return "manual", f"unknown mode '{mode}'; treated as manual"
    return mode, None


def candidates(cfg: dict) -> list[int]:
    """Jobs whose readiness allows a draft and that have none yet, best first, one per requirement."""
    from radar.tools.applications import center_rows

    rows = [r for r in center_rows(cfg) if r["category"] in DRAFTABLE and r["channel"] == "email" and r["draft_id"] is None
            and r["resume_recommendation"] == "auto" and r["recipient"]]
    rows.sort(key=lambda r: -(r["score"] or 0))
    out, seen = [], set()
    for r in rows:
        if r["requirement_key"] and r["requirement_key"] in seen:
            continue
        seen.add(r["requirement_key"])
        out.append(r["job_id"])
    return out


def ensure_application(job_id: int, mode: str) -> int:
    with session_scope() as s:
        app = s.scalars(select(Application).where(Application.job_id == job_id)).first()
        if app is None:
            job = s.get(Job, job_id)
            app = Application(job_id=job_id, status="shortlisted", profile=job.best_profile, mode=mode,
                              requirement_key=job.requirement_key)
            s.add(app)
            s.flush()
            s.add(ApplicationEvent(application_id=app.id, from_status=None, to_status="shortlisted", note="drafted by the radar"))
        return app.id


@tool("apply.draft_ready", category="apply", description="Create approval-pending drafts for ready QA jobs")
def draft_ready(ctx, limit: int | None = None) -> dict:
    from radar.outreach import DraftRefused, start_outreach

    mode, note = mode_of(ctx.cfg)
    a = ctx.cfg.get("application") or {}
    if mode == "manual":
        return {"drafted": 0, "refused": 0, "skipped": "manual mode", "note": note}
    if a.get("paused"):
        return {"drafted": 0, "refused": 0, "skipped": "paused in Settings", "note": note}
    limit = int(limit if limit is not None else a.get("drafts_per_run", 10))
    drafted = refused = 0
    reasons: dict[str, int] = {}
    for job_id in candidates(ctx.cfg)[:limit]:
        app_id = ensure_application(job_id, mode)
        try:
            start_outreach(app_id, "email")
            drafted += 1
        except DraftRefused as e:
            refused += 1
            key = str(e).split(":")[0]
            reasons[key] = reasons.get(key, 0) + 1
    return {"drafted": drafted, "refused": refused, "refused_reasons": reasons, "mode": mode, "note": note}


def run(ctx: AgentContext, state: dict) -> AgentResult:
    r = ctx.call("apply.draft_ready")
    if r.get("skipped"):
        return AgentResult(agent=NAME, status="skipped", summary=f"no drafts: {r['skipped']}", metrics=r)
    return AgentResult(agent=NAME, status="success", metrics=r,
                       summary=f"{r['drafted']} drafts awaiting your approval" + (f", {r['refused']} refused" if r["refused"] else ""))
