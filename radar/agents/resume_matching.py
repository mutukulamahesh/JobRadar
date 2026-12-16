"""Resume Matching Agent: best resume profile per job with matched/missing skills (deterministic).

Profiles come from config/skills.yaml; an uploaded resume for a profile replaces its skill list
with skills actually found in the resume (never invented). Optional LLM semantic match: M4.
"""

from __future__ import annotations

from sqlalchemy import or_, select

from radar.config import config_hash
from radar.db import session_scope
from radar.models import Job, JobMatch, Resume, utcnow
from radar.runtime import AgentContext, AgentResult, tool
from radar.tools.scoring import match_profile

NAME = "resume_matching"
PURPOSE = "Match jobs to your resume profiles, recommend the best resume, explain matched/missing skills"
ALLOWED_TOOLS = ["match.*"]


def effective_profiles(cfg: dict) -> dict:
    profiles = {k: dict(v) for k, v in cfg.get("profiles", {}).items()}
    with session_scope() as s:
        for r in s.scalars(select(Resume).order_by(Resume.uploaded_at)):
            if r.profile in profiles and r.skills:
                profiles[r.profile]["skills"] = r.skills
                profiles[r.profile]["resume_id"] = r.id
                profiles[r.profile]["label"] = f"{profiles[r.profile].get('label', r.profile)} ({r.filename})"
    return profiles


@tool("match.score_pending", category="match", description="Match jobs needing scoring against all profiles")
def score_pending(ctx) -> dict:
    profiles = effective_profiles(ctx.cfg)
    h = config_hash(ctx.cfg, "ranking", "tracks", "search", "profiles")
    n = 0
    with session_scope() as s:
        # new/changed jobs, plus everything scored under an older configuration (profiles/weights changed)
        jobs = list(s.scalars(select(Job).where(Job.status == "open", or_(
            Job.needs_scoring.is_(True), Job.scored_config.is_(None), Job.scored_config != h))))
        for job in jobs:
            jd = {"skills": job.skills, "role_family": job.role_family, "role_relevance": job.role_relevance}
            results = [match_profile(jd, k, p, ctx.cfg) for k, p in profiles.items()]
            best = max(results, key=lambda r: r["total"]) if results else None
            existing = {m.profile: m for m in s.scalars(select(JobMatch).where(JobMatch.job_id == job.id))}
            for r in results:
                m = existing.get(r["profile"]) or JobMatch(job_id=job.id, profile=r["profile"])
                m.resume_id = profiles[r["profile"]].get("resume_id")
                m.skill_score, m.role_score, m.total = r["skill_score"], r["role_score"], r["total"]
                m.matched_skills, m.missing_skills, m.explanation = r["matched"], r["missing"], r["explanation"]
                m.method, m.computed_at = "deterministic_v1", utcnow()
                m.basis = "resume" if m.resume_id else "template"
                s.add(m)
            if best:
                job.best_profile, job.match_score = best["profile"], best["total"]
                job.match_basis = "resume" if profiles[best["profile"]].get("resume_id") else "template"
            n += 1
    return {"jobs_matched": n, "profiles": len(profiles)}


def run(ctx: AgentContext, state: dict) -> AgentResult:
    r = ctx.call("match.score_pending")
    return AgentResult(agent=NAME, status="success", summary=f"matched {r['jobs_matched']} jobs against {r['profiles']} profiles", metrics=r)
