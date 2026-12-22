"""Resume Selection (Phase 2): pick one of your active resumes for a QA job, deterministically.

Score = 0.50 skill overlap (same formula as profile matching) + 0.30 role-family fit + 0.20 seniority fit.
Seniority matters so the architect resume is not chosen for every job: a mid-level QA Engineer role
prefers a QA Engineer / SDET resume. Resumes are never modified and no skill is ever added: matched skills
are the intersection of the job's skills and the skills extracted from that resume file.

Recommendation:
  auto     clear best resume (score >= application.auto_resume_score and a clear margin) -> used for drafts
  manual   a resume fits but the choice is close or weak -> you confirm it in the Application Center
  missing  no active resume, or none reaches application.min_resume_score -> "Resume missing"
"""

from __future__ import annotations

import re

from radar.tools.scoring import match_profile

RESUME_FAMILIES = {
    "qa_architect": "QA Architect", "qa_lead": "QA Lead", "qa_engineer": "QA Engineer", "sdet": "SDET",
    "test_automation": "Test Automation Engineer", "ai_qa": "AI QA Engineer",
}
SENIORITY = ["junior", "mid", "senior", "lead", "architect"]
RELATED = {frozenset(p) for p in [("qa_architect", "qa_lead"), ("sdet", "test_automation"), ("qa_engineer", "test_automation"),
                                   ("qa_engineer", "sdet"), ("qa_lead", "qa_engineer")]}

P_AI = re.compile(r"\b(ai|llm|genai|gen ai|agentic|ml|model|evals?|evaluation)\b", re.I)
P_ARCH = re.compile(r"\barchitect", re.I)
P_LEAD = re.compile(r"\b(lead|manager|head|director)\b", re.I)
P_SDET = re.compile(r"\bsdet\b|\b(engineer|developer|development engineer)\s+in\s+test\b|\bdevelop(er|ment)\s+test\b", re.I)
P_AUTO = re.compile(r"\bautomation\b", re.I)
P_YEARS = re.compile(r"\b(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", re.I)


def job_family(title: str, qa_class: str | None) -> str:
    t = title or ""
    if qa_class == "ai_quality" or (P_AI.search(t) and qa_class != "qa"):
        return "ai_qa"
    if P_ARCH.search(t):
        return "qa_architect"
    if P_LEAD.search(t):
        return "qa_lead"
    if P_SDET.search(t):
        return "sdet"
    if P_AUTO.search(t):
        return "test_automation"
    return "qa_engineer"


def job_seniority(title: str, description: str = "") -> str:
    t = (title or "").lower()
    if re.search(r"\b(architect|principal|distinguished)\b", t):
        return "architect"
    if re.search(r"\b(lead|manager|head|director|staff)\b", t):
        return "lead"
    years = [int(y) for y in P_YEARS.findall(f"{title} {(description or '')[:1500]}") if int(y) <= 30]
    if re.search(r"\b(senior|sr\.?|iii)\b", t) or (years and max(years) >= 8):
        return "senior"
    if re.search(r"\b(junior|jr\.?|associate|entry|graduate|intern)\b|\bi\b$", t):
        return "junior"
    return "mid"


def family_fit(job_fam: str, resume_fams: list[str]) -> float:
    if job_fam in resume_fams:
        return 1.0
    if any(frozenset((job_fam, f)) in RELATED for f in resume_fams):
        return 0.5
    return 0.15


def seniority_fit(job_level: str, resume_level: str | None) -> float:
    if not resume_level or resume_level not in SENIORITY:
        return 0.5
    d = abs(SENIORITY.index(job_level) - SENIORITY.index(resume_level))
    return {0: 1.0, 1: 0.7, 2: 0.35}.get(d, 0.1)


def score_resume(job: dict, resume: dict, cfg: dict) -> dict:
    jf, jl = job_family(job["title"], job.get("qa_class")), job_seniority(job["title"], job.get("description_text") or "")
    m = match_profile({"skills": job.get("skills") or [], "role_family": None}, resume["key"], {"skills": resume["skills"]}, cfg)
    ff, sf = family_fit(jf, resume["role_families"]), seniority_fit(jl, resume["seniority"])
    if len(job.get("skills") or []) < 2:  # the posting names (almost) no skills: judge by role and level only
        total = round(0.6 * ff + 0.4 * sf, 4)
    else:
        total = round(0.5 * m["skill_score"] + 0.3 * ff + 0.2 * sf, 4)
    return {"resume_id": resume["id"], "label": resume["label"], "total": total, "skill_score": m["skill_score"],
            "family_fit": ff, "seniority_fit": sf, "job_family": jf, "job_seniority": jl,
            "matched": m["matched"], "missing": m["missing"]}


def select(job: dict, resumes: list[dict], cfg: dict) -> dict:
    """-> {resume_id, score, confidence, recommendation, reason, matched, missing, ranked}"""
    acfg = cfg.get("application") or {}
    lo, hi = float(acfg.get("min_resume_score", 0.35)), float(acfg.get("auto_resume_score", 0.55))
    jf, jl = job_family(job["title"], job.get("qa_class")), job_seniority(job["title"], job.get("description_text") or "")
    if not resumes:
        return {"resume_id": None, "score": None, "confidence": None, "recommendation": "missing", "matched": [],
                "missing": sorted(job.get("skills") or []), "ranked": [],
                "reason": f"no active resume uploaded (this job wants a {RESUME_FAMILIES[jf]} resume, {jl} level)"}
    ranked = sorted((score_resume(job, r, cfg) for r in resumes), key=lambda x: x["total"], reverse=True)
    best = ranked[0]
    margin = best["total"] - (ranked[1]["total"] if len(ranked) > 1 else 0.0)
    why = (f"{best['label']}: {len(best['matched'])}/{len(job.get('skills') or [])} job skills"
           + (f" ({', '.join(best['matched'][:5])})" if best["matched"] else "")
           + f"; role {RESUME_FAMILIES[best['job_family']]} (fit {best['family_fit']:.2f}); job level {best['job_seniority']}"
           f" (fit {best['seniority_fit']:.2f})")
    if best["total"] < lo:
        return {"resume_id": None, "score": best["total"], "confidence": "low", "recommendation": "missing",
                "matched": best["matched"], "missing": best["missing"], "ranked": ranked,
                "reason": f"no resume fits well enough (best {best['total']:.2f} < {lo:.2f}): {why}. "
                          f"Upload a {RESUME_FAMILIES[jf]} resume."}
    if len(job.get("skills") or []) < 2:
        why += "; the posting lists no skills to compare: please confirm"
        conf, rec = "low", "manual"
    elif best["total"] >= hi and margin >= 0.05 and best["family_fit"] == 1.0:
        conf, rec = "high", "auto"
    elif best["total"] >= hi and best["family_fit"] == 1.0:
        conf, rec = "medium", "manual"
        why += f"; close to {ranked[1]['label']} ({ranked[1]['total']:.2f}): please confirm"
    elif best["total"] >= hi:
        conf, rec = "medium", "manual"
        why += f"; no {RESUME_FAMILIES[jf]} resume uploaded: please confirm this one or upload one"
    else:
        conf, rec = ("medium" if best["family_fit"] >= 0.5 else "low"), "manual"
    return {"resume_id": best["resume_id"], "score": best["total"], "confidence": conf, "recommendation": rec,
            "matched": best["matched"], "missing": best["missing"], "ranked": ranked, "reason": why}


def resume_text(name: str, data: bytes) -> str:
    """Plain text of a PDF / DOCX resume (read only)."""
    import io

    if name.lower().endswith(".pdf"):
        from pypdf import PdfReader

        return "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(data)).pages)
    import docx

    return "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)


def resume_defaults(profile: str, cfg: dict) -> dict:
    p = (cfg.get("profiles") or {}).get(profile) or {}
    return {"label": p.get("label", profile), "role_families": list(p.get("role_families") or []),
            "seniority": p.get("seniority")}


def ensure_metadata(session, cfg: dict) -> int:
    """Fill label / role families / seniority / file path for resumes uploaded before Phase 2 (idempotent)."""
    from sqlalchemy import select as sql_select

    from radar.config import DATA_DIR, config_hash
    from radar.models import Resume
    from radar.tools.text import extract_skills

    key = config_hash(cfg, "skills")
    n = 0
    for r in session.scalars(sql_select(Resume)):
        d = resume_defaults(r.profile, cfg)
        changed = False
        if not r.label:
            r.label, changed = d["label"], True
        if not r.role_families and d["role_families"]:
            r.role_families, changed = d["role_families"], True
        if not r.seniority and d["seniority"]:
            r.seniority, changed = d["seniority"], True
        if not r.file_path and (DATA_DIR / "resumes" / r.filename).exists():
            r.file_path, changed = f"resumes/{r.filename}", True
        if r.active is None:
            r.active, changed = True, True
        if r.skills_key != key:  # skill taxonomy changed: re-read the same file (the resume itself is never modified)
            p = DATA_DIR / (r.file_path or f"resumes/{r.filename}")
            if p.exists():
                try:
                    r.skills = extract_skills(resume_text(p.name, p.read_bytes()), cfg)
                except Exception:  # noqa: BLE001  (unreadable file: keep the skills extracted at upload)
                    pass
            r.skills_key, changed = key, True
        n += changed
    return n


def active_resumes(session) -> list[dict]:
    from sqlalchemy import select as sql_select

    from radar.models import Resume

    return [{"id": r.id, "key": r.profile, "label": r.label or r.profile, "skills": list(r.skills or []),
             "role_families": list(r.role_families or []), "seniority": r.seniority, "file_path": r.file_path}
            for r in session.scalars(sql_select(Resume).where(Resume.active.is_not(False)).order_by(Resume.id))]
