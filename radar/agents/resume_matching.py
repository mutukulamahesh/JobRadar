"""Resume Matching Agent: best resume profile per job with matched/missing skills (deterministic), and
Resume Selection (Phase 2): which of your *active* resumes to use for each QA job, with a confidence and
an auto / manual / missing recommendation (radar/tools/resumes.py).

Profiles come from config/skills.yaml; an uploaded resume for a profile replaces its skill list
with skills actually found in the resume (never invented). Resumes are never modified.
"""

from __future__ import annotations

from sqlalchemy import select

from radar.db import session_scope
from radar.models import Job, JobMatch, Resume, utcnow
from radar.rescoring import needs_match_clause
from radar.runtime import AgentContext, AgentResult, tool
from radar.tools import resumes as resume_sel
from radar.tools.scoring import match_profile

NAME = "resume_matching"
PURPOSE = "Match jobs to your resume profiles and select the resume to send, with matched/missing skills and confidence"
ALLOWED_TOOLS = ["match.*"]


def effective_profiles(cfg: dict) -> dict:
    profiles = {k: dict(v) for k, v in cfg.get("profiles", {}).items()}
    with session_scope() as s:
        for r in s.scalars(select(Resume).where(Resume.active.is_not(False)).order_by(Resume.uploaded_at)):
            if r.profile in profiles and r.skills:
                profiles[r.profile]["skills"] = r.skills
                profiles[r.profile]["resume_id"] = r.id
                profiles[r.profile]["label"] = f"{profiles[r.profile].get('label', r.profile)} ({r.filename})"
    return profiles


@tool("match.score_pending", category="match", description="Match jobs needing scoring against all profiles")
def score_pending(ctx) -> dict:
    profiles = effective_profiles(ctx.cfg)
    n = selected = 0
    with session_scope() as s:
        resume_sel.ensure_metadata(s, ctx.cfg)
        s.flush()
        active = resume_sel.active_resumes(s)
        # new/changed jobs, plus everything scored under an older configuration (profiles/weights changed)
        jobs = list(s.scalars(select(Job).where(Job.status == "open", needs_match_clause(ctx.cfg))))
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
            apply_selection(job, active, ctx.cfg)
            selected += job.resume_id is not None
            n += 1
    return {"jobs_matched": n, "profiles": len(profiles), "resumes_active": len(active), "resume_selected": selected}


def apply_selection(job: Job, active: list[dict], cfg: dict) -> None:
    if job.qa_class not in ("qa", "ai_quality", "uncertain"):
        job.resume_id = job.resume_score = job.resume_confidence = job.resume_reason = job.resume_recommendation = None
        job.resume_matched, job.resume_missing = [], []
        return
    r = resume_sel.select({"title": job.title, "qa_class": job.qa_class, "skills": job.skills or [],
                           "description_text": job.description_text}, active, cfg)
    job.resume_id, job.resume_score, job.resume_confidence = r["resume_id"], r["score"], r["confidence"]
    job.resume_reason, job.resume_recommendation = r["reason"][:2000], r["recommendation"]
    job.resume_matched, job.resume_missing = r["matched"], r["missing"]


@tool("match.select_resumes", category="match", description="Re-run resume selection for open QA jobs (after resume changes)")
def select_all(ctx) -> dict:
    with session_scope() as s:
        resume_sel.ensure_metadata(s, ctx.cfg)
        s.flush()
        active = resume_sel.active_resumes(s)
        jobs = list(s.scalars(select(Job).where(Job.status == "open")))
        for job in jobs:
            apply_selection(job, active, ctx.cfg)
    return {"jobs": len(jobs), "resumes_active": len(active)}


def run(ctx: AgentContext, state: dict) -> AgentResult:
    r = ctx.call("match.score_pending")
    return AgentResult(agent=NAME, status="success", metrics=r,
                       summary=f"matched {r['jobs_matched']} jobs against {r['profiles']} profiles; "
                               f"resume selected for {r['resume_selected']} ({r['resumes_active']} active resumes)")
