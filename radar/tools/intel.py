"""Job enrichment: turns raw postings from any source into normalized knowledge-base fields."""

from __future__ import annotations

from datetime import datetime

from radar.runtime import tool
from radar.tools.qa_relevance import classify as qa_classify
from radar.tools.text import (
    classify_sponsorship, classify_title, classify_text_roles, extract_skills, parse_location, parse_requirement,
)


def build_job_fields(*, cfg: dict, source: str, external_id: str, title: str, company_name: str,
                     description: str, location: str | None = None, employment_type: str | None = None,
                     workplace_hint: str | None = None, apply_url: str | None = None, source_url: str | None = None,
                     posted_at: datetime | None = None, posted_at_source: str = "unknown",
                     salary_min: float | None = None, salary_max: float | None = None, comp_text: str | None = None,
                     company_id: int | None = None, board_pk: int | None = None, sender: str | None = None,
                     free_text_roles: bool = False, hn_visa_tag: bool = False) -> dict:
    role = classify_title(title, cfg)
    from_text = False
    if not role.family and free_text_roles:
        role = classify_text_roles(f"{title}\n{description}", cfg)
        from_text = bool(role.family)
    req = parse_requirement(f"{title}\n{employment_type or ''}\n{description}", employment_type=employment_type, sender=sender)
    loc = parse_location(location, f"{title} {workplace_hint or ''} {description[:600]}", cfg)
    workplace = loc.workplace
    if workplace_hint and workplace_hint.lower() in ("remote", "hybrid", "onsite", "on-site"):
        workplace = workplace_hint.lower().replace("on-site", "onsite")
    spons = classify_sponsorship(description, hn_visa_tag=hn_visa_tag)
    skills = extract_skills(f"{title}\n{description}", cfg)
    # a role found only somewhere in free text (HN "Company | Remote | Full-time" posts) is not a QA title: the post
    # must show testing responsibilities itself
    qa = qa_classify(title, description, skills, None if from_text else role.family, cfg)
    family, relevance = role.family, role.relevance
    if family is None and qa.family:  # testing responsibilities under another title (Phase 1)
        family, relevance = qa.family, 0.7 if qa.qa_class in ("qa", "ai_quality") else 0.5
    return {
        "source": source,
        "external_id": external_id,
        "board_id": board_pk,
        "company_id": company_id,
        "company_name": company_name[:300],
        "title": title[:400],
        "role_family": family,
        "role_relevance": relevance,
        "qa_class": qa.qa_class,
        "qa_reasons": qa.reasons,
        "track": req.track,
        "arrangement": req.arrangement,
        "c2c_status": req.c2c_status,
        "c2c_evidence": req.c2c_evidence,
        "c2c_condition": req.c2c_condition,
        "employment_type_raw": (employment_type or None) and employment_type[:100],
        "location": (location or None) and location[:400],
        "workplace": workplace,
        "is_us": loc.is_us,
        "is_dfw": loc.is_dfw,
        "salary_min": salary_min if salary_min is not None else req.salary_min,
        "salary_max": salary_max if salary_max is not None else req.salary_max,
        "rate_min": req.rate_min,
        "rate_max": req.rate_max,
        "comp_text": (comp_text or req.comp_text or None) and (comp_text or req.comp_text)[:200],
        "duration": req.duration,
        "duration_months": req.duration_months,
        "description_text": description,
        "skills": skills,
        "apply_url": apply_url,
        "source_url": source_url or apply_url,
        "contact_name": req.contact_name,
        "contact_email": req.contact_email,
        "contact_phone": req.contact_phone,
        "posted_at": posted_at,
        "posted_at_source": posted_at_source if posted_at else "unknown",
        "sponsorship_status": spons.status,
        "sponsorship_flags": {**spons.flags, **({"no_c2c": True} if req.no_c2c else {})},
        "sponsorship_evidence": spons.evidence,
    }


@tool("intel.build_job_fields", category="intel", description="Normalize a raw posting into job fields", log_calls=False)
def build_job_fields_tool(ctx, **kwargs) -> dict:
    return build_job_fields(cfg=ctx.cfg, **kwargs)


# ---------------------------------------------------------------- re-deriving stored jobs

# Bump when parsing/classification logic changes. Together with a hash of the classification config
# (roles, excludes, skills, local cities) it decides when stored jobs must be re-derived, because an
# unchanged posting is never re-fetched and would otherwise keep the old, worse parse forever.
PARSER_VERSION = 10  # 4: gazetteer location (D-01); 5: c2c_status (R-03); 6: clause-level C2C + evidence (D-19); 7: QA relevance; 8: C2C form-field labels; 9: relay domains, email titles, full-time temp; 10: HN free-text QA
DERIVED = ("title", "role_family", "role_relevance", "qa_class", "qa_reasons", "track", "arrangement", "c2c_status", "c2c_evidence", "c2c_condition", "location", "workplace", "is_us", "is_dfw",
           "salary_min", "salary_max", "rate_min", "rate_max", "comp_text", "duration", "duration_months", "skills",
           "contact_name", "contact_email", "contact_phone", "sponsorship_status", "sponsorship_flags", "sponsorship_evidence")


def parser_key(cfg: dict) -> str:
    from radar.config import config_hash

    return f"{PARSER_VERSION}:{config_hash(cfg, 'roles', 'role_match_order', 'title_excludes', 'seniority', 'skills', 'search', 'qa_relevance')}"


def rederive_fields(job, cfg: dict) -> dict:
    """Recompute derived fields from what is stored (title, location, description, employment type).
    Structured values only an API supplied (ATS salary, ATS workplace type) are kept."""
    desc = job.description_text or ""
    title, location, hint, emp = job.title, job.location, None, job.employment_type_raw
    hn_visa = any(e.get("rule") == "hn_visa_tag" for e in (job.sponsorship_evidence or []))
    if job.source == "hn":
        from radar.tools.sources import hn_header_fields

        hf = hn_header_fields(desc.split("\n", 1)[0])
        title, location, hint, emp, hn_visa = hf["title"], hf["location"], hf["workplace_hint"], hf["employment_type"], hf["hn_visa"]
    elif job.source in ("ashby", "lever") and job.workplace in ("remote", "hybrid", "onsite"):
        hint = job.workplace
    company = job.company_name
    if job.source == "email":
        title, company = email_title_company(job)
    f = build_job_fields(cfg=cfg, source=job.source, external_id=job.external_id, title=title, company_name=company or "",
                         description=desc, location=location, employment_type=emp, workplace_hint=hint,
                         salary_min=job.salary_min if job.source in ("greenhouse", "lever", "ashby") else None,
                         salary_max=job.salary_max if job.source in ("greenhouse", "lever", "ashby") else None,
                         free_text_roles=job.source == "hn", hn_visa_tag=hn_visa,
                         sender=f"{job.contact_name} <{job.contact_email}>" if job.source == "email" and job.contact_email and job.contact_name else None)
    out = {k: f[k] for k in DERIVED}
    if job.source == "email":
        out["company_name"] = f["company_name"]
    return out


def email_title_company(job) -> tuple[str, str]:
    """Stored email jobs: apply newer title / vendor parsing without guessing.
    The title changes only when the new one extends the stored one ("Agentic" -> "Agentic AI QA Engineer");
    the company changes only when the stored name was derived from an email domain (not read from the email)."""
    import re

    from radar.tools.compose import clean_title
    from radar.tools.email_parse import (
        P_EMAIL as EP, QA_WORD, ROLE_NOUN, UNKNOWN_COMPANY, _title_of, _vendor_company, clean_subject, legacy_company_label,
    )

    desc, meta = job.description_text or "", job.mail_meta or {}
    title, company = job.title or "", job.company_name or ""
    for cand in (_title_of(desc), clean_subject(meta["subject"]) if meta.get("subject") else None):
        if not cand or cand == title:
            continue
        a, b = clean_title(title).lower(), clean_title(cand).lower()
        extra = b[len(a):] if a and b.startswith(a) else ""
        if (extra.strip() and len(cand) <= 300 and (ROLE_NOUN.search(extra) or QA_WORD.search(extra))
                and not re.search(r"[\d_\[\](),'\"]|\b(?:shared|posted|jobs|remote|onsite|hybrid|w2|c2c|contract)\b", extra)):
            title = cand
            break
    addrs = [a for a in (meta.get("reply_to"), meta.get("from_email")) if a] + [m.group(0) for m in EP.finditer(desc)]
    derived = {legacy_company_label(a.split("@", 1)[1]) for a in addrs if "@" in a}
    if company in derived or company.startswith("Unknown (") or not company:
        company = _vendor_company(meta.get("reply_to"), meta.get("from_email"), desc) or UNKNOWN_COMPANY
    return title, re.sub(r"\s+", " ", company).strip()


@tool("intel.reparse_outdated", category="intel", description="Re-derive stored jobs parsed by older logic or config")
def reparse_outdated(ctx) -> dict:
    from sqlalchemy import select

    from radar.db import session_scope
    from radar.models import Job, SourceState, utcnow

    key = parser_key(ctx.cfg)
    with session_scope() as s:
        st = s.get(SourceState, "parser")
        if st is not None and (st.cursor or {}).get("key") == key:
            return {"reparsed": 0, "changed": 0, "filtered": 0, "key": key}
        n = changed = filtered = 0
        for job in s.scalars(select(Job).where(Job.status.in_(["open", "filtered"]))):
            n += 1
            new = rederive_fields(job, ctx.cfg)
            diff = {k: v for k, v in new.items() if getattr(job, k) != v}
            if diff:
                changed += 1
                for k, v in diff.items():
                    setattr(job, k, v)
                job.needs_scoring = True
            # no longer matches any target role (e.g. a new title exclude) -> hide; reversible if config changes back
            if new["role_family"] is None and job.status == "open":
                job.status = "filtered"
                filtered += 1
            elif new["role_family"] is not None and job.status == "filtered":
                job.status = "open"
        if st is None:
            st = SourceState(key="parser", cursor={})
            s.add(st)
        st.cursor = {"key": key}
        st.last_run_at = st.last_success_at = utcnow()
    return {"reparsed": n, "changed": changed, "filtered": filtered, "key": key}
