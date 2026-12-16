"""Opportunity Ranking Agent: track-specific, explainable 0-100 scores with history."""

from __future__ import annotations

from sqlalchemy import or_, select

from radar.config import config_hash
from radar.db import session_scope
from datetime import timedelta

from radar.models import Company, Job, JobMatch, JobScore, utcnow
from radar.runtime import AgentContext, AgentResult, tool
from radar.tools.scoring import score_job

NAME = "opportunity_ranking"
PURPOSE = "Score opportunities per track (contract vs full-time) with transparent explanations"
ALLOWED_TOOLS = ["rank.*"]


def company_dict(c: Company | None) -> dict | None:
    if c is None:
        return None
    return {k: getattr(c, k) for k in ("team_size", "industry", "description", "is_staffing_likely", "funding_stage",
                                        "sponsor_status", "sponsor_link_confidence", "perm_history")}


def job_dict(j: Job) -> dict:
    return {k: getattr(j, k) for k in ("track", "arrangement", "workplace", "is_us", "is_dfw", "salary_min", "salary_max",
                                        "rate_min", "rate_max", "posted_at", "first_seen_at", "sponsorship_status",
                                        "sponsorship_flags", "role_family", "role_relevance")}


def needs_rescore_clause(cfg: dict):
    """New/changed jobs, jobs scored under another config, and jobs whose freshness has decayed since scoring."""
    h = config_hash(cfg, "ranking", "tracks", "search", "profiles")
    hours = float(cfg["ranking"].get("rescore_every_hours", 6))
    return or_(Job.needs_scoring.is_(True), Job.scored_config.is_(None), Job.scored_config != h,
               Job.scored_at.is_(None), Job.scored_at < utcnow() - timedelta(hours=hours))


@tool("rank.score_pending", category="rank", description="Score jobs needing (re)scoring")
def score_pending(ctx, rescore_all: bool = False) -> dict:
    cfg = ctx.cfg
    h = config_hash(cfg, "ranking", "tracks", "search", "profiles")
    n = blocked = high = 0
    with session_scope() as s:
        q = select(Job).where(Job.status == "open")
        if not rescore_all:
            q = q.where(needs_rescore_clause(cfg))
        jobs = list(s.scalars(q))
        companies = {c.id: c for c in s.scalars(select(Company).where(Company.id.in_({j.company_id for j in jobs if j.company_id})))}
        for job in jobs:
            match = None
            if job.best_profile:
                m = s.scalars(select(JobMatch).where(JobMatch.job_id == job.id, JobMatch.profile == job.best_profile)).first()
                if m:
                    match = {"total": m.total, "explanation": m.explanation}
            r = score_job(job_dict(job), company_dict(companies.get(job.company_id)), cfg, match)
            changed = job.score != r["total"]
            job.score, job.score_components, job.score_explanation = r["total"], r["components"], r["explanation"]
            job.eligibility_blocker, job.scored_config, job.needs_scoring = r["blocker"], h, False
            job.scored_at = utcnow()
            if changed:
                s.add(JobScore(job_id=job.id, track=job.track, total=r["total"], components=r["components"],
                               explanation=r["explanation"], config_hash=h))
            n += 1
            blocked += bool(r["blocker"])
            high += r["total"] >= cfg["ranking"].get("high_priority_threshold", 70)
    return {"scored": n, "blocked": blocked, "high_priority": high, "config_hash": h}


def run(ctx: AgentContext, state: dict) -> AgentResult:
    r = ctx.call("rank.score_pending", rescore_all=NAME in (state.get("forced_agents") or []))
    return AgentResult(agent=NAME, status="success",
                       summary=f"scored {r['scored']} jobs ({r['high_priority']} high priority, {r['blocked']} with eligibility blockers)",
                       metrics=r)
