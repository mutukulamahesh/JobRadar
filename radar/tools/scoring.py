"""Matching + ranking + verification logic (deterministic, explainable)."""

from __future__ import annotations

import re
from datetime import datetime

from radar.models import utcnow
from radar.tools.text import normalize_company_name

# ---------------------------------------------------------------- matching


def match_profile(job: dict, profile_key: str, profile: dict, cfg: dict) -> dict:
    """Skill overlap + role-family fit for one resume profile. Never adds skills the profile lacks."""
    job_skills = set(job.get("skills") or [])
    prof_skills = set(profile.get("skills") or [])
    matched = sorted(job_skills & prof_skills)
    missing = sorted(job_skills - prof_skills)
    # Coverage of what the job asks for, with a floor so short JDs aren't over-rewarded.
    denom = max(len(job_skills), 5)
    skill_score = min(1.0, len(matched) / denom * 1.25)
    fam = job.get("role_family")
    roles = cfg.get("roles", {})
    target_profile = roles.get(fam, {}).get("resume_profile") if fam else None
    role_score = (job.get("role_relevance") or 0) * (1.0 if target_profile == profile_key else 0.6)
    total = round(0.55 * skill_score + 0.45 * role_score, 4)
    expl = (f"{profile.get('label', profile_key)}: {len(matched)}/{len(job_skills)} job skills matched"
            + (f" ({', '.join(matched[:6])})" if matched else "")
            + (f"; missing: {', '.join(missing[:5])}" if missing else ""))
    return {"profile": profile_key, "skill_score": round(skill_score, 4), "role_score": round(role_score, 4),
            "total": total, "matched": matched, "missing": missing, "explanation": expl}


# ---------------------------------------------------------------- ranking


def freshness_score(posted_at: datetime | None, first_seen: datetime | None, now: datetime | None = None) -> tuple[float, str]:
    now = now or utcnow()
    if posted_at:
        h = (now - posted_at).total_seconds() / 3600
        basis = "posted"
        s = 1.0 if h <= 24 else 0.85 if h <= 48 else 0.6 if h <= 24 * 7 else 0.35 if h <= 24 * 21 else 0.15
    elif first_seen:
        h = (now - first_seen).total_seconds() / 3600
        basis = "first seen (posting date unverified)"
        s = 0.6 if h <= 24 else 0.45 if h <= 72 else 0.25
    else:
        return 0.3, "unknown"
    return s, f"{basis} {h:.0f}h ago" if h < 72 else f"{basis} {h / 24:.0f}d ago"


def location_score(job: dict, cfg: dict) -> tuple[float, str]:
    wp, is_us, dfw = job.get("workplace"), job.get("is_us"), job.get("is_dfw")
    if is_us is False:
        return 0.05, "outside US"
    if dfw:
        return 1.0, "DFW"
    if wp == "remote":
        return (1.0, "remote US") if is_us else (0.75, "remote (US eligibility unclear)")
    relocate = cfg.get("search", {}).get("relocation_ok", False)
    if wp == "hybrid":
        return (0.5 if relocate else 0.3), "hybrid outside DFW"
    if wp == "onsite":
        return (0.45 if relocate else 0.25), "onsite outside DFW"
    return 0.5, "location unknown"


def comp_score(job: dict, cfg: dict) -> tuple[float, str]:
    track = job.get("track")
    if track == "contract":
        c = cfg["tracks"]["contract"]
        hi = job.get("rate_max") or job.get("rate_min")
        if not hi:
            return 0.5, "rate not stated"
        if hi >= c["rate_target_min"]:
            return 1.0, f"${job.get('rate_min'):.0f}-{hi:.0f}/hr meets target"
        if hi >= c["rate_min_hourly"]:
            return 0.7, f"${hi:.0f}/hr above minimum"
        return 0.2, f"${hi:.0f}/hr below minimum"
    f = cfg["tracks"]["fulltime"]
    hi = job.get("salary_max") or job.get("salary_min")
    if not hi:
        return 0.5, "salary not stated"
    if hi >= f["salary_target_min"]:
        return 1.0, f"up to ${hi / 1000:.0f}K"
    if hi >= f["salary_min"]:
        return 0.7, f"up to ${hi / 1000:.0f}K (above minimum)"
    return 0.2, f"up to ${hi / 1000:.0f}K (below minimum)"


SPONSOR_EMPLOYER_SCORES = {"h1b_approvals": 0.85, "recent_lca": 0.8, "lca_history": 0.6, "perm_only": 0.55, "unknown": 0.3}


def sponsorship_score(job: dict, company: dict | None) -> tuple[float, str]:
    st = job.get("sponsorship_status")
    if st == "explicit_yes":
        return 1.0, "job states visa sponsorship"
    if st == "conditional_transfer":
        return 0.9, "job considers H-1B transfer/sponsorship"
    if st == "explicit_no":
        return 0.0, "job states no sponsorship"
    emp = (company or {}).get("sponsor_status") or "unknown"
    s = SPONSOR_EMPLOYER_SCORES.get(emp, 0.3)
    if (company or {}).get("sponsor_link_confidence") and company["sponsor_link_confidence"] < 0.9:
        s = 0.3 + (s - 0.3) * 0.6  # probable (name-only) link -> discounted
    label = {"unknown": "no sponsorship info"}.get(emp, f"employer history: {emp.replace('_', ' ')} (historical, not a guarantee)")
    if st == "conflicting":
        s = min(s, 0.5)
        label += "; job text conflicting"
    return s, label


def employer_fit(company: dict | None, cfg: dict) -> tuple[float, str]:
    if not company:
        return 0.5, "employer unknown"
    s, notes = 0.5, []
    lo, hi = cfg["tracks"]["fulltime"].get("preferred_company_size", [51, 1000])
    ts = company.get("team_size")
    if ts:
        if lo <= ts <= hi:
            s += 0.25
            notes.append(f"{ts} employees")
        elif ts < lo:
            s += 0.1
            notes.append(f"small ({ts})")
        else:
            notes.append(f"large ({ts})")
    if company.get("is_staffing_likely"):
        s -= 0.3
        notes.append("likely staffing/consulting")
    inds = [i.lower() for i in cfg["tracks"]["fulltime"].get("preferred_industries", [])]
    blob = f"{company.get('industry') or ''} {company.get('description') or ''}".lower()
    if any(i in blob for i in inds):
        s += 0.15
        notes.append("preferred industry")
    return max(0.0, min(1.0, s)), ", ".join(notes) or "no size/industry data"


def stability(company: dict | None) -> tuple[float, str]:
    if not company:
        return 0.5, "unknown"
    stage = (company.get("funding_stage") or "").lower()
    if "growth" in stage or "public" in stage or re.search(r"series [c-z]", stage):
        return 0.8, company.get("funding_stage")
    if stage:
        return 0.55, company.get("funding_stage")
    if company.get("sponsor_status") in ("recent_lca", "h1b_approvals"):
        return 0.7, "steady sponsorship filings"
    return 0.5, "unknown"


def arrangement_score(job: dict, cfg: dict) -> tuple[float, str]:
    scores = cfg["tracks"]["contract"].get("arrangement_scores", {})
    arr = job.get("arrangement") or "unknown"
    s = float(scores.get(arr, 0.5))
    note = arr.replace("_", " ")
    c2c = job.get("c2c_status")
    if c2c == "excluded" or ((job.get("sponsorship_flags") or {}).get("no_c2c") and arr != "c2c"):
        s = min(s, 0.3)
        note += " (no C2C)"
    elif c2c == "conditional":
        s = min(s, 0.8)  # depends on a condition you may not meet (e.g. approved vendors only)
        note += f" (C2C conditional: {job.get('c2c_condition') or 'see evidence'})"
    elif c2c == "unknown":
        note += " (C2C not stated or contradictory: ask the recruiter)"
    elif c2c == "confirmed" and arr != "c2c":
        note += " (C2C accepted)"
    return s, note


def contract_blocker(job: dict, cfg: dict | None) -> str | None:
    """Personal 1099 does not fit an existing employer arrangement (R-03): 1099-only posts are blocked unless
    tracks.contract.allow_1099 is true. A post that also offers C2C is classified C2C and never lands here."""
    if job.get("track") != "contract" or job.get("arrangement") != "1099":
        return None
    allow = bool(((cfg or {}).get("tracks", {}).get("contract", {}) or {}).get("allow_1099", False))
    return None if allow else "1099 only (personal 1099 not allowed; see Settings)"


def eligibility_blocker(job: dict, cfg: dict | None = None) -> str | None:
    f = job.get("sponsorship_flags") or {}
    if job.get("is_us") is False:
        return "location outside the US"
    if f.get("citizenship_required"):
        return "US citizenship / GC required"
    if f.get("clearance_required"):
        return "security clearance required"
    if f.get("no_h1b"):
        return "no H-1B candidates"
    if job.get("track") == "fulltime" and job.get("sponsorship_status") == "explicit_no":
        return "no visa sponsorship"
    return contract_blocker(job, cfg)


def score_job(job: dict, company: dict | None, cfg: dict, match: dict | None) -> dict:
    track = job.get("track") or "fulltime"
    weights = cfg["ranking"][track]
    comps: dict[str, tuple[float, str]] = {}
    comps["skill_match"] = ((match or {}).get("total", 0.0), (match or {}).get("explanation", "no profile match"))
    comps["freshness"] = freshness_score(job.get("posted_at"), job.get("first_seen_at"))
    comps["location"] = location_score(job, cfg)
    comps["compensation"] = comp_score(job, cfg)
    if track == "fulltime":
        comps["sponsorship"] = sponsorship_score(job, company)
        comps["employer_fit"] = employer_fit(company, cfg)
        comps["stability"] = stability(company)
    else:
        comps["arrangement"] = arrangement_score(job, cfg)
    total_w = sum(weights.get(k, 0) for k in comps) or 1
    total = sum(weights.get(k, 0) * v for k, (v, _) in comps.items()) / total_w * 100
    # Relevance is our confidence the job is in scope at all (title match 0.85-1.0; a role only mentioned in a
    # multi-role post's body ~0.5). It scales the score instead of being one more weighted term, so a weakly
    # matched post can't ride high on sponsorship/freshness alone.
    rel = job.get("role_relevance")
    factor = 0.5 + 0.5 * min(1.0, rel) if rel is not None else 1.0
    total *= factor
    blocker = eligibility_blocker(job, cfg)
    if blocker:
        total = min(total, 20.0)
    parts = [f"{k.replace('_', ' ')} {v:.2f} ({why})" for k, (v, why) in sorted(comps.items(), key=lambda kv: -weights.get(kv[0], 0)) if weights.get(k)]
    if factor < 1.0:
        parts.append(f"role relevance {rel:.2f} -> x{factor:.2f}")
    explanation = f"{total:.0f}/100 [{track}] " + ("BLOCKED: " + blocker + " | " if blocker else "") + "; ".join(parts)
    return {"total": round(total, 1), "components": {k: {"score": round(v, 3), "why": why, "weight": weights.get(k, 0)} for k, (v, why) in comps.items()},
            "explanation": explanation, "blocker": blocker}


# ---------------------------------------------------------------- verification helpers


# Duplicate detection (D-03). Distinct requisitions must never be merged: "SDET", "Senior SDET", "SDET II" and
# "SDET III" at one company are four jobs. Two listings are the same job only on positive evidence.

SENIORITY_TOKENS = {
    "intern": "intern", "internship": "intern", "junior": "junior", "jr": "junior", "associate": "junior", "entry": "junior",
    "mid": "mid", "intermediate": "mid", "senior": "senior", "sr": "senior", "staff": "staff", "principal": "principal",
    "lead": "lead", "distinguished": "distinguished", "head": "head", "chief": "chief",
    "i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "1": "1", "2": "2", "3": "3", "4": "4", "5": "5",
}
TITLE_NOISE = re.compile(r"\b(remote|hybrid|on-?site|onsite|contract|contractor|contract to hire|c2h|c2c|w2|full[- ]?time|"
                         r"part[- ]?time|ft|pt|us|usa|united states|temporary|temp|perm|permanent|urgent|immediate|needed|"
                         r"opening|position|role|job)\b")
REQ_ID = re.compile(r"\b(?:req(?:uisition)?|job|position|posting)\s*(?:id|#|no\.?|number|code)\s*[:#]?\s*([A-Z]{0,5}[-_]?\d{3,}[A-Z0-9-]*)"
                    r"|\b(?:req(?:uisition)?)\s*[:#]\s*([A-Z]{0,5}[-_]?\d{3,}[A-Z0-9-]*)", re.I)
def seniority_of(title: str) -> frozenset[str]:
    words = re.findall(r"[a-z0-9]+", (title or "").lower())
    return frozenset(SENIORITY_TOKENS[w] for w in words if w in SENIORITY_TOKENS and not (w == "lead" and "team" in words))


def core_title(title: str) -> str:
    t = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", (title or "").lower())  # "(Remote)", "[Contract]"
    t = re.sub(r"[^a-z0-9+#/ ]", " ", t)
    t = TITLE_NOISE.sub(" ", t)
    t = " ".join(w for w in t.split() if w not in SENIORITY_TOKENS)
    return t


def requisition_id(*texts: str | None) -> str | None:
    for t in texts:
        m = REQ_ID.search(t or "")
        if m:
            return (m.group(1) or m.group(2)).upper().strip("-_")
    return None


def normalize_url(url: str | None) -> str | None:
    """Identity-preserving URL key (D-14): canonical job links, tracking removed, unknown parameters kept."""
    from radar.tools.urls import job_identity

    return job_identity(url)


def location_key(location: str | None) -> str | None:
    if not location:
        return None
    if re.search(r"remote|anywhere", location, re.I):
        return "remote"
    return re.sub(r"[^a-z ]", "", location.lower().split(",")[0]).strip() or None


def _same_host_distinct_links(a: dict, b: dict) -> bool:
    """Two application links on the same ATS/job board that identify different jobs (two Indeed jk's, two
    Greenhouse job ids) are two openings."""
    from urllib.parse import urlsplit

    from radar.tools.urls import is_application_url

    ua, ub = normalize_url(a.get("apply_url")), normalize_url(b.get("apply_url"))
    if not ua or not ub or ua == ub or not (is_application_url(a.get("apply_url")) and is_application_url(b.get("apply_url"))):
        return False
    return urlsplit("https://" + ua).hostname == urlsplit("https://" + ub).hostname


def duplicate_verdict(a: dict, b: dict) -> tuple[str, str]:
    """a/b: company, title, location, source, external_id, board_id, apply_url, description.

    -> (verdict, reason), verdict one of
       same      positive identity evidence (same record / requisition id / application URL / matching descriptions)
       possible  same company, title (incl. seniority) and location, but nothing more to compare
       distinct  hard evidence of two openings (same ATS board, different requisition ids or job links); a
                 duplicate group may never contain a distinct pair, directly or through a third listing (D-16)
       different not the same job (company, seniority, title, location or description differ)
    """
    from rapidfuzz import fuzz

    if a.get("source") == b.get("source") and a.get("external_id") and a.get("external_id") == b.get("external_id"):
        return "same", "same source record"
    if a.get("board_id") and a.get("board_id") == b.get("board_id"):
        return "distinct", "distinct requisitions on the same board"  # an ATS gives every opening its own id
    ca, cb = normalize_company_name(a.get("company") or ""), normalize_company_name(b.get("company") or "")
    if not ca or not cb or (ca != cb and fuzz.token_sort_ratio(ca, cb) < 92):
        return "different", "different company"
    ra = requisition_id(a.get("title"), a.get("description"))
    rb = requisition_id(b.get("title"), b.get("description"))
    if ra and rb:
        return ("same", "same requisition id") if ra == rb else ("distinct", "different requisition ids")
    ua, ub = normalize_url(a.get("apply_url")), normalize_url(b.get("apply_url"))
    if ua and ua == ub:
        return "same", "same application URL"
    if _same_host_distinct_links(a, b):
        return "distinct", "different job links on the same job site"
    if seniority_of(a.get("title")) != seniority_of(b.get("title")):
        return "different", "different seniority"
    ta, tb = core_title(a.get("title")), core_title(b.get("title"))
    if not ta or not tb or fuzz.token_sort_ratio(ta, tb) < 92:
        return "different", "different title"
    la, lb = location_key(a.get("location")), location_key(b.get("location"))
    if la and lb and la != lb:
        return "different", "different location"
    da, db = (a.get("description") or "")[:3000], (b.get("description") or "")[:3000]
    if len(da) >= 300 and len(db) >= 300:
        sim = fuzz.token_set_ratio(da.lower(), db.lower())
        if sim < 70:
            return "different", f"different descriptions ({sim:.0f}%)"
        return "same", f"same title, company and location; descriptions {sim:.0f}% similar"
    return "possible", "same title, company and location"


def is_duplicate(a: dict, b: dict) -> tuple[bool, str]:
    """Pairwise view (evals): same or possible -> duplicate. Grouping uses duplicate_verdict directly."""
    v, why = duplicate_verdict(a, b)
    return v in ("same", "possible"), why


