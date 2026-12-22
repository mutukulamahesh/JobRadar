"""Opportunity Ranking Agent: track-specific, explainable 0-100 scores with history."""

from __future__ import annotations

from sqlalchemy import select

from radar.db import session_scope
from radar.models import Company, Job, JobMatch, JobScore, utcnow
from radar.rescoring import needs_rescore_clause, scoring_config_hash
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
    return {k: getattr(j, k) for k in ("track", "arrangement", "c2c_status", "c2c_condition", "workplace", "is_us", "is_dfw", "salary_min", "salary_max",
                                        "rate_min", "rate_max", "posted_at", "first_seen_at", "sponsorship_status",
                                        "sponsorship_flags", "role_family", "role_relevance")}


@tool("rank.apply_exclusions", category="rank", description="Re-check excluded employers / recruiters on identity fields")
def apply_exclusions(ctx) -> dict:
    from radar.tools import exclusions

    return exclusions.apply_all(ctx.cfg)


@tool("rank.group_requirements", category="rank", description="Group the same client requirement sent by several vendors")
def group_requirements(ctx) -> dict:
    from radar.tools.applications import assign_requirement_keys

    with session_scope() as s:
        return {"changed": assign_requirement_keys(s)}


@tool("rank.score_pending", category="rank", description="Score jobs needing (re)scoring")
def score_pending(ctx, rescore_all: bool = False) -> dict:
    cfg = ctx.cfg
    h = scoring_config_hash(cfg)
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
            if job.exclusion_status == "excluded":  # never recommended, alerted or drafted (kept for the excluded view)
                r["blocker"] = "excluded employer / recruiter"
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
    ex = ctx.call("rank.apply_exclusions")
    ctx.call("rank.group_requirements")
    r = ctx.call("rank.score_pending", rescore_all=NAME in (state.get("forced_agents") or []))
    r["excluded"], r["exclusion_review"] = ex["excluded"], ex["review"]
    return AgentResult(agent=NAME, status="success",
                       summary=f"scored {r['scored']} jobs ({r['high_priority']} high priority, {r['blocked']} with eligibility blockers)",
                       metrics=r)
